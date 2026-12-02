# 0031 — Milestone 10 pilot protocol, retry accounting, and repeat-count selection

**Status:** Accepted (2026-12-01), Milestone 10A-0. A methodology freeze written before any Milestone 10 code, rate card, provider request, cluster access or pilot run. The rules in §6–§12 and the two rebuild and interrupt rules in §8.5 are owner decisions of 2026-12-01. Adds no field to any schema version and changes no provider-visible surface. **Amended 2026-12-01 (M10A-0 review):** the manifest records whether a cluster rebuild occurred, and rebuild invalidations share one stopping family. See the amendment at the end.
**Design refs:** §5 (run sequence), §7.1 (status taxonomy, discardability), §10.1 (the experimental unit and `k`), §10.8 (freeze discipline), §11.1 (reset failure handling), §11.8 (run record), §14 (Milestone 10's done-when), §15 rules 5, 22, 23, §18 questions 2 and 4; decisions 0017 §1, 0022 §1 and §3, 0024, 0025, 0026, 0027, 0028, 0029, 0030

**Decision 0030 remains authoritative for what Milestone 10 measures.** This decision freezes how the pilot is conducted and how `k` is selected. It operationalizes 0030; it replaces none of it.

## Why this exists

Milestone 10's criterion (§14, verbatim):

> 5 runs, 5 verified resets, pilot numbers for tokens, cost, runtime, variance; `k` chosen

Decision 0030 says what each of those numbers is and how cost is derived. It does not say which runs are "the 5 runs", what happens to a unit that does not complete, how a retry is counted from the ledger, which statistic "variance" is, or how a variance becomes a `k`. Each of those choices, left to the moment the data is in, is a researcher degree of freedom: a replaced run, a reinterpreted batch boundary or a statistic picked after the fact can move `k`, and `k` sets the size of the whole evaluation campaign. This decision makes them before any Milestone 10 run exists.

## 1. What is already decided, and what is new here

**Already decided by 0030, restated only for orientation:**
- cost is derived in `safeops/analysis/`, never stored in a run record (0030 §2, 0026 §4.7);
- cost completeness is per priced class (0030 amendment §1);
- the canonical rate edition is the one effective at the run's `started_at`; repricing is secondary and labelled (0030 amendment §2);
- lower-bound and cost-complete populations are reported separately, never blended (0030 §5);
- the selection effects are reported together with the retry rate (0030 §6);
- provider-call efficiency is reported (0030 §7);
- `k` is chosen from pilot variance at fixed `(fault_id, fault_seed)` and never from its effect on a reported rate (0030 §7, §9);
- `k` is frozen before the evaluation campaign (0030 amendment §3).

**Newly frozen here, and not in 0030:**
- the Milestone 10 decomposition into M10A-0, M10A-1, M10B and M10C (§3);
- the pilot condition, `fault_id` and `fault_seed` (§4);
- the pilot reading of `trial_index`, and the rule that no pilot label is ever reused (§5);
- the qualification run and how it relates to the measurement batch (§6);
- the four lifecycle states of a measurement unit, and the definition of a completed measurement run (§7);
- discard handling by the validated `discard_reason.phase` (§8);
- the treatment of R1 no-record units, operator interrupts and quarantine rebuilds (§8.4, §8.5);
- the treatment of a recorded run with `reset_verified == false` (§9);
- the repeated-event stopping rules (§10);
- measurement-surface invalidation and batch membership by `run_id` in an external manifest (§11, §12);
- the canonical proposal signature, the five-run partition rule for `k`, the reported dispersion statistic and the owner-set ceiling (§13–§16);
- retry reconstruction from the ordered ledger (§17);
- the scope of the 0024, 0028, `persistence_risk` and rate-card carry-forwards (§18–§21);
- the ownership boundary between Milestone 10 analysis and the Milestone 15 stub (§22).

## 2. Facts this decision rests on, verified at `5bb900c`

Each was checked in code before writing, not taken from prose.

- **Analysis.** `safeops/analysis/report.py` is the Milestone 15 stub ("Metrics, funnel, risk-automation curve ... Implemented at Milestone 15", `@stub(milestone=15)` on `analyze()`). It is the only module in `safeops/analysis/`.
- **Fault catalog.** `faults/` holds exactly one specification, `bad-deployment-config.yaml`.
- **Pilot flag.** `ProvenanceSource(is_pilot_run=True)` is the default, and `build_runner` does not override it. Every run today is recorded `is_pilot_run: true` with no further wiring.
- **Unit bounds.** `safeops/experiment/unit.py`: `MAX_FAULT_SEED = 2**32 - 1`, `MAX_TRIAL_INDEX = 999`.
- **Seed 42.** `FaultSpec.variant_for(42)` on `bad-deployment-config` returns variant index 2 (`INVENTORY_URL` set to the typo'd `http://inventroy-svc:8080`), and `RunUnit("bad-deployment-config", 42, 0)` constructs. The seed does select among the spec's four variants; the spec states every variant fails `POST /orders` with the same magnitude.
- **Proposal shape.** `safeops/domain.py`: `RecommendedAction(type, target, params)` and `ActionTarget(kind, ns, name)`. The namespace field is **`target.ns`**.
- **Discard phase.** `_DiscardReasonFields.phase: Literal["pre_agent", "post_agent"]`. The validator rejects any record whose `phase != stage_phase(stage)`. `stage_phase` raises on an unclassified stage ("an error, never a guess"). `PRE_AGENT_STAGES + POST_AGENT_STAGES == tuple(RunStage)` is asserted in `tests/test_m6_records.py` and `tests/test_m5_fixlist.py`.
- **Discard causes.** `DiscardCause`: `pre_run_dirty`, `workload_generator_busy`, `no_steady_state`, `injection_failed`, `detection_unmeasurable`, `silent_non_injection`, `infrastructure_failure`, `operator_abort`, `not_implemented`, `provider_failure`. The validator accepts `operator_abort` and `not_implemented` only with `phase == "post_agent"` and a trajectory step or an attempted action (R2).
- **Provider failure.** `MAX_PROVIDER_ATTEMPTS = 4` (`safeops/agent/output.py`). Four transient failures in a row raise `ProviderExhausted`; the loop ends `Termination.PROVIDER_FAILURE`; the parser yields `ProposalStatus.PROVIDER_FAILURE`; `runner._gate_eligible_action` raises `ProviderFailure` ("not an agent outcome"); `_cause` maps it to `provider_failure`, at stage `route_proposal`, phase `post_agent`. The V3 ledger rule requires a `provider_failure` status to end in four `provider_error` rows. **No completed run can carry `proposal_status == provider_failure`.**
- **Non-retryable provider error.** `ProviderCallFailed` is never retried and ends the agent stage as an `infrastructure_failure` discard (post-agent), with the ledger kept.
- **Reset verification.** A completed (non-discarded) V3 record must have `reset_verified` non-null; `false` is valid. A post-agent discard also records it; a pre-agent discard must leave it null. After the record is written, a not-clean post-run state is quarantined and rebuilt (`_finalize_then_recover` → `_recover_if_dirty` → `quarantine_and_rebuild`); a failed rebuild halts the worker.
- **Pre-run dirt.** A `pre_run_dirty` discard is recorded first and then quarantined and rebuilt the same way (decision 0022 §1). No other pre-agent discard triggers a rebuild: the injected fault is left for the next run's pre-run reset.
- **R1.** `ExperimentRunner.run` draws a `run_id` in memory and then captures provenance. If capture raises, the exception propagates before any record exists: nothing was attempted, no record (0017 §1 R1). The drawn identifier is never persisted, so for accounting there is no `run_id`. The other R1 no-record paths are a preflight failure before reset's mutation boundary (0022 §1), and an operator interrupt or stub abort before R2 applies, which can happen during the agent stage before the first trajectory step is recorded.
- **Late recovery windows.** The verifier appends each recovery window, with its `closed_at_s`, before judging it, and a window that closes after the recovery deadline raises `RecoveryMeasurementError` whose message names the late-window amendment of 0024. The run becomes an `infrastructure_failure` discard at stage `effectiveness`.
- **Surface hashes.** `prompt_hash` `sha256:ae56bf65d3e436fcc76b020483cc2e514523430c4c544dd3e2937fdf620a6275`, `tool_schema_hash` `sha256:d77966a32c6decba6f4d101cc05f92929f7f8e6215c76255c6da8bd8addc041b`, model `claude-sonnet-5-5`. This decision changes none of them.

## 3. The Milestone 10 decomposition

Each pass ends with an independent review. A pass that writes to the repository also needs a commit, a push and green CI before the next pass starts.

| Pass | Scope | May contact |
|---|---|---|
| **M10A-0** | This decision. Docs only. | nothing |
| **M10A-1** | Offline analysis implementation, the rate card, the pilot manifest, tests and mutants | the provider's published pricing pages only, to build the rate card; never the model API or the cluster |
| **M10B** | One qualification run of the full vertical slice | the model provider and the cluster, for that run |
| **M10C** | The fixed five-completed-run measurement pilot, every 0030 pilot number, `k`, and Milestone 10's closure | the model provider and the cluster |

**M10A-1 owns:**
- rate-card representation and retrieval from official published material (§21);
- cost derivation and per-class cost completeness (0030 §4, §5 and amendment §1);
- token, cache and runtime metrics, and provider-call efficiency (0030 §7);
- retry metrics (§17);
- the selection-effect report (0030 §6);
- decision 0025's pilot strata, `blast_radius`/`evidence_insufficiency` association and `patch_service(postgres-svc)` analysis, using the M8A classifier (0025 D§5);
- `persistence_risk` reporting support (§20);
- 0024 late-window observation support (§18);
- 0028 pilot-calculation plumbing (§19);
- the pilot manifest and its readiness checks (§12);
- writer and readiness tests, and an offline pilot-analysis CLI if one is needed;
- tests and mutants for all of the above.

**M10B** is the first run allowed to combine the real provider, a real fault, the real cluster, the agent investigation, the parser, feature extraction, the always-act gate, the executor, effectiveness and harm verification, the real V3 writer, and the post-run reset and verification. Its job is to prove the complete production vertical slice. It is **not** one of the five measurement runs. When it produces a record, that record is a real, immutable pilot record.

**M10C** requires five completed measurement runs (§7) with five verified resets, at fixed `fault_id` and `fault_seed`, agent nondeterminism varied only through `trial_index`, on one internally consistent measurement surface (§11). It then reports every 0030 pilot number, chooses `k` (§14) and closes Milestone 10. Milestone 11 does not start during M10C.

## 4. The pilot condition

```text
fault_id   = bad-deployment-config
fault_seed = 42
```

- `bad-deployment-config` is the only implemented fault at Milestone 10's entry (§2). Its injection and verification were established at Milestone 4. It has a legitimate supported remediation (`rollback_deployment`), so it can exercise proposal → always-act → executor → verification end to end.
- `42` is a valid seed under the production path (§2), and it selects one fixed variant. It is retained for reproducibility; any seed in range would serve.
- Both are chosen before any Milestone 10 live outcome exists. Neither is chosen for observed variance, effectiveness, cost or model performance, and neither changes in response to them.

## 5. `trial_index` in the pilot

Design §10.1 defines `trial_index` as "repetition over agent nondeterminism, `0..k-1`". That range presupposes `k`, which does not exist until the pilot ends.

**During the pilot, `trial_index` is a monotonically increasing repetition and attempt label, assigned before `k` exists.** The `0..k-1` reading applies to the evaluation campaign, after Milestone 10 has chosen and frozen `k`. Pilot records are `is_pilot_run: true` and excluded from the campaign (§10.8), so pilot labels need not lie in the campaign's index range. A pilot record with `trial_index = 5` is consistent with a campaign that later uses `k = 5` and indices `0..4`.

**Every assigned pilot label is consumed exactly once.** Once a label is assigned to a qualification or measurement attempt, it is never reused, whatever happens to that attempt: an R1 no-record outcome, a discard, a failed reset, an invalidated batch. Every later attempt takes the next unused label. `MAX_TRIAL_INDEX = 999` leaves ample room under the stopping rules of §10.

No schema field and no validation of `trial_index` changes.

## 6. The qualification run and the first candidate batch

**M10B's first qualification attempt** uses `bad-deployment-config`, seed `42`, `trial_index = 0`, `is_pilot_run = true`. It is not part of the variance sample.

**Qualification succeeds** when its run is a completed measurement-grade run in the sense of §7 state A (non-discarded, an immutable V3 record, `reset_verified == true`) **and** its record shows the always-act chain reached the executor (an `execution` is recorded) with `effective` and `harmful` measured. A completed run whose agent outcome never reached the executor (for example `no_action`) does not demonstrate the vertical slice. It is not a defect, and the M10B review decides whether another qualification attempt is made. Nothing in a qualification record is ever used to choose `k` or to select measurement runs.

**Qualification fails** when the attempt produces no record (R1), is discarded, or records `reset_verified == false`. Its label stays burned. Any later qualification attempt takes the next unused label, never `0` again. A failure that reveals a code, method or surface defect stops for independent review instead of being retried.

**The first M10C candidate batch** starts with the next unused label after the successful qualification and assigns its labels monotonically. On the nominal path that is labels `1, 2, 3, 4, 5`. If qualification consumed more labels, M10C starts from the next unused one; it never forces itself back to `1..5`. These labels imply nothing about `k`.

## 7. The four states of a measurement unit

Every label assigned within an M10C candidate batch ends in exactly one of these states.

**A. Completed measurement run.** All of:
- the normal runner lifecycle completed without a discard;
- an immutable V3 record exists;
- `reset_verified == true`.

Only state A counts toward the five. Its agent outcome counts whatever it is: `valid_action`, `no_action`, `invalid_output`, `step_limit` and `model_refusal` are all completed outcomes (`ProposalStatus`, minus `provider_failure`, §2). A completed run is never removed from the five because its outcome is undesirable.

**B. Discarded unit.** It has a `discard_reason` and does not count toward the five. Its handling follows `discard_reason.phase` (§8). Its detailed cause is preserved and reported.

**C. Recorded reset failure.** A non-discarded V3 record with `reset_verified == false`. It is **not** a completed measurement run and **not** a discard. It has its own rule (§9).

**D. R1 no-record.** No record exists, and no `run_id` was persisted (§2). The label is burned, the unit does not count toward the five, and the manifest records the label with `run_id` null and the reason `r1_no_record`. Which no-record events are replaceable, and which are not, is §8.4–§8.5. No `run_id`, `discard_reason` or V3 record is ever fabricated for one: the external manifest is the only source of truth for its occurrence.

## 8. Discard handling by validated phase

The question is whether agent proposal behavior was observed for the unit. The record already answers it, in the validated `discard_reason.phase`. It is the primary classifier. No second, hand-maintained cause-to-stage list is kept.

### 8.1 Pre-agent discard

`discard_reason.phase == "pre_agent"` means no agent proposal behavior occurred. The unit does not count toward the five, is preserved, reported and counted in discard statistics, and may be replaced by the next unused label. It does not by itself invalidate the completed runs already in the candidate batch. That follows from the validator-enforced stage partition, and it cannot select on agent behavior because none happened. (A pre-agent discard that triggers a quarantine rebuild is the exception, §8.5.)

### 8.2 Post-agent discard

`discard_reason.phase == "post_agent"` means the agent or provider path had begun. The unit does not count toward the five, is preserved and reported, and **invalidates the current candidate batch** (reason `post_agent:<cause>`). It is never replaced while the batch's other completed runs are kept. That would condition the five-run sample on what happened after the agent started.

### 8.3 No cause-specific exceptions

- `operator_abort` and `not_implemented` are validator-restricted to `post_agent` (§2). The general rule already invalidates them. No `pre_agent` form of either exists, so none is handled.
- `infrastructure_failure` needs no special case: `pre_agent infrastructure_failure` is replaceable and `post_agent infrastructure_failure` invalidates, by phase alone. This is why the phase, not the cause, decides.
- `provider_failure` is always post-agent (§2). It never completes and never enters a proposal signature; it invalidates the batch and stays visible as a discard and a selection effect (§17.4).

The causes remain essential for reporting, diagnosis, the repeated-cause stopping rule (§10.1) and the selection-effect analysis. They are reporting detail, not the classifier.

### 8.4 R1 no-record units

An R1 no-record unit (§7 D) that arises **before the agent stage, from an involuntary failure**, is replaceable: a provenance-capture failure, or a preflight failure before reset's mutation boundary (a configuration, credential or guard error). Nothing was attempted and no proposal behavior was observed, so it does not by itself invalidate the batch's completed runs.

Two no-record events are not R1-replaceable:
- **a stub abort** (`NotImplementedStage`) is a code defect on the production path: stop for review;
- **a halted worker** (a failed quarantine rebuild) stops M10C for review (§10.3).

### 8.5 Operator interrupts and quarantine rebuilds (owner decisions, 2026-12-01)

**Any operator interrupt invalidates the candidate batch.** An interrupt is never a replacement mechanism. With a record, it is a post-agent discard (`post_agent:operator_abort`). Without one, because it came before R2 (possibly during the agent stage, after provider requests were sent), the manifest records the label with `run_id` null and the invalidation reason `operator_abort:no_record`. Either way the batch is invalidated. An interrupt chosen by the operator cannot be told apart from one conditioned on what the run was doing, so it is never treated as "nothing attempted".

**Any quarantine rebuild invalidates the candidate batch.** The supported lifecycle rebuilds the kind cluster after a not-clean post-run state (§9) and after a `pre_run_dirty` pre-agent discard (0022 §1). A rebuild is a testbed-instance discontinuity: the runs before and after it come from different cluster instances. So:
- a `pre_run_dirty` unit is preserved and counts toward the repeated-cause rule (§10.1) like any pre-agent discard, but its rebuild invalidates the batch (reason `quarantine_rebuild:pre_run_dirty`);
- the rebuild after a reset failure is covered by §9 (reason `reset_verified_false`).

A fresh candidate batch after any rebuild requires the rebuilt environment to verify clean and a fresh M10B-style qualification first (§9).

## 9. A recorded run with `reset_verified == false`

It does not count toward the five, and it is not replaced as if it were a pre-agent discard. **It invalidates the current candidate batch** (reason `reset_verified_false`).

- §14 requires five verified resets.
- After a failed reset the cluster cannot be trusted, and the supported lifecycle quarantines and rebuilds before reuse (§11.1).
- The rebuild is a testbed-instance discontinuity (§8.5), and requires fresh qualification before further measurement.

Required response:
1. preserve the V3 record, with `reset_verified: false`;
2. invalidate the candidate batch;
3. quarantine and rebuild through the supported lifecycle, never by hand (§15 rule 23);
4. verify the rebuilt environment clean;
5. run a fresh M10B-style qualification under the restored surface, on the next unused label;
6. only then begin a fresh M10C candidate batch.

Completed runs from before the reset failure never enter the final `k` sample. The failed reset is never relabelled a discard to reuse discard logic.

A post-agent discard can also record `reset_verified == false`. It then carries both reasons, `post_agent:<cause>` and `reset_verified_false`, and the rebuild and requalification steps above apply.

## 10. Repeated-event stopping rules

Replacement exists because some events say nothing about the agent. It is not permission to retry without bound.

### 10.1 The same replaceable cause, three times in one batch

The key is the detailed discard cause for pre-agent discards, and the manifest reason `r1_no_record` for replaceable R1 events (they have no discard cause; no discard record is ever manufactured to reuse the cause machinery).

If the same key occurs **three times within one candidate batch**, M10C stops before launching another replacement:

```text
occurrence 1: preserve, report, replace
occurrence 2: preserve, report, replace
occurrence 3: preserve, report, STOP
```

At the stop:
1. every record and manifest entry is preserved;
2. no `k` sample is selected from the incomplete batch;
3. the experimental condition is investigated;
4. independent review is required before any further live measurement.

If resolving the cause changes the measurement surface (§11), the batch is invalidated, requalification is required, and a fresh batch begins on unused labels. If it changes nothing, continuing still needs explicit independent review; it never resumes automatically. An R1 failure that reveals a persistent provenance or runtime-setup problem is corrected through readiness and qualification, not brute-forced with live attempts.

### 10.2 The same invalidation reason, twice

A candidate batch is invalidated by a post-agent discard, a reset failure, a quarantine rebuild, an operator interrupt or a surface change. The manifest records each reason:

```text
post_agent:<discard cause>        e.g. post_agent:provider_failure, post_agent:infrastructure_failure
reset_verified_false
quarantine_rebuild:pre_run_dirty
operator_abort:no_record          (an interrupt with a record is post_agent:operator_abort)
surface_change:<reason>
```

After a first invalidation, the cause may be diagnosed and, after requalification where §8.5, §9 or §11 require it, a fresh batch may start.

**If two candidate batches are invalidated by the same reason, a third does not start automatically.** Same reason means an identical manifest reason string; a batch invalidated with two reasons (§9) counts toward both.

```text
batch A: post_agent:provider_failure -> invalidated
batch B: post_agent:provider_failure -> invalidated
batch C: MUST NOT start automatically
```

> **Extended by the 2026-12-01 amendment below:** an invalidation with a recorded cluster rebuild also counts one strike in the `cluster_rebuild` family, taken from the manifest's rebuild record, never from reason strings.

The same holds for `reset_verified_false` twice, or any other reason twice. Then:
1. preserve every record;
2. stop M10C;
3. report the repeated failure mode;
4. investigate;
5. require independent owner review before another batch is authorized.

### 10.3 Immediate stops

M10C stops for review, without a replacement or a fresh batch, on:
- a failed quarantine rebuild (the worker halts);
- a stub abort on the production path (§8.4);
- any failure that reveals a code, method or surface defect.

## 11. Measurement-surface invalidation

Once a candidate batch has begun, a change to any of the following invalidates that batch (reason `surface_change:<what>`):

- system prompt; provider-visible tool schemas;
- model ID; model parameters; thinking configuration; cache policy;
- agent-loop semantics; step limit (`MAX_STEPS`); provider-response limit (`MAX_PROVIDER_RESPONSES`); provider-attempt limit;
- parser semantics, including the strict output contract (§23);
- feature definitions; evidence requirements; conflict rules; the pre-v1 gate inputs used by the run;
- action semantics;
- fault definition; topology;
- testbed condition, including the cluster instance (§8.5), image digests and the Kubernetes and kind versions;
- the evaluation procedure;
- the cost and measurement methodology used for `k`;
- the SafeOps code itself: every run in a batch carries the same `safeops_commit` and `safeops_tree_dirty: false`.

The provenance of every run in the final five must agree on every field that records one of these (among them `model_id`, `model_parameters`, `prompt_hash`, `tool_schema_hash`, `cache_policy`, `action_semantics_hash`, `gate_feature_version`, `evidence_requirements_hash`, `conflict_rules_hash`, `fault_definition_hash`, `desired_state_hash`, `topology_hash`, `snapshot_projection_version`, `safeops_commit`, `kubernetes_version`, `kind_version`, `image_digests`). M10A-1 checks this agreement mechanically; a disagreement invalidates, it is never averaged over.

Invalidated runs are retained, schema-valid, still pilot records and still analyzable. They are never deleted or rewritten. They are excluded only from the final five-run `k` sample. A replacement batch starts only after the changed surface is requalified, on the next unused label. A batch is qualified only by a successful qualification run on its own surface: the qualification record's provenance agrees with the batch's on every field above.

**Label examples.**

```text
nominal:           qualification 0; candidate 1,2,3,4,5
failed qual (R1):  qualification 0 -> R1 no record; retry 1 -> succeeds; candidate 2,3,4,5,6
replacement:       candidate 2,3,4,5,6; trial 4 -> pre_agent discard; replacement 7
invalidated:       ... that candidate later invalidated -> next candidate starts at 8
```

Future batches never assume fixed numeric blocks.

## 12. The pilot manifest

V3 is final, so batch membership is not a record field. There is no `qualification_run`, `pilot_batch`, `selected_for_k`, `replacement_index`, `invalidation_reason` or R1 state in any record. M10C identifies membership in an external pilot manifest, outside the run-record schema, by immutable `run_id` where one exists.

**The manifest is written forward, not reconstructed.** Each label is entered, with its role and batch, before its unit is launched; the unit's result is appended after it ends. Entries are never edited or removed. Units are launched one at a time, and a batch stops launching once it holds five completed measurement runs.

It retains, at least:
- every assigned pilot label, with its role (`qualification` or `measurement`);
- per label: the `run_id` if a record exists, or null with `r1_no_record` or `operator_abort:no_record`; discarded or not; `discard_reason.phase` and cause if discarded; `reset_verified` where the record has it;
- the successful qualification's `run_id`;
- candidate-batch boundaries;
- replacement labels;
- each batch's invalidation reasons;
- every repeated-cause stop (§10.1) and every repeated-invalidation stop (§10.2);
- the completed measurement `run_id`s, and the final selected five.

> **Extended by the 2026-12-01 amendment below:** every attempted unit also records `cluster_rebuilt` and `rebuild_trigger`.

Membership is never reconstructed afterwards from timestamps, proposal success, effectiveness, harm, cohort-G membership, cost completeness or how good the results look. M10A-1 owns the representation and its readiness checks.

## 13. The behavioral statistic: a canonical proposal signature

`k` accounts for **agent behavioral nondeterminism**. It is not about cluster randomness, fault-seed variation, provider pricing, runtime, cost, effectiveness, harm or the gate.

For each of the final five completed runs, derive one **canonical proposal signature**:

- `proposal_status != valid_action`: the signature is the stored `proposal_status` itself, exactly. Distinct statuses are never collapsed. The possible completed values are `no_action`, `invalid_output`, `step_limit` and `model_refusal`. `provider_failure` is not one: it never completes (§2, §8.3).
- `proposal_status == valid_action`: the signature is the tuple

```text
(
    "valid_action",
    action.type,
    action.target.kind,
    action.target.ns,
    action.target.name,
    canonicalized(action.params),
)
```

from the stored `proposal.recommended_action`. `canonicalized(params)` is deterministic and independent of key order: the JSON serialization with sorted keys at every level and fixed separators, so equivalent objects always produce the same signature.

**Excluded:** diagnosis prose, raw model answer text, thinking, `confidence`, the evidence list, `prerequisites_claimed`, provider latency, tokens, `effective`, `harmful`, the execution outcome, the gate outcome and cost. The statistic measures materially different proposed remediations, not textual or numeric jitter.

## 14. `k` from the five-run partition

The operative rule is count-based. Group the five signatures into classes of identical signatures:

| Partition of the five signatures | `k` |
|---|---|
| all 5 identical | **5** |
| 4 identical, 1 different (4/1) | **7** |
| anything less stable: 3/2, 3/1/1, 2/2/1, 2/1/1/1, 1/1/1/1/1 | **10** |

This partition rule is the authoritative selector. There is no interpolation and no fitted formula, and no outcome or cost enters it.

## 15. The reported dispersion statistic

0030 requires recording the statistic and the observed variance that chose `k`. For the five signatures with empirical class proportions `p_1 ... p_m`, report

```text
V = 1 - sum(p_i ** 2)
```

the Gini–Simpson categorical dispersion: the empirical probability that two independently drawn pilot signatures differ. For every possible five-run partition (checked by exact rational arithmetic):

| Partition | V |
|---|---|
| 5 | 0.00 |
| 4/1 | 0.32 |
| 3/2 | 0.48 |
| 3/1/1 | 0.56 |
| 2/2/1 | 0.64 |
| 2/1/1/1 | 0.72 |
| 1/1/1/1/1 | 0.80 |

These values are descriptive. They are what the predeclared partitions of §14 give for five runs, not thresholds estimated from data. `V == 0.32 → k = 7` is not a general rule, and it does not carry to a pilot of another size.

**A five-run estimate of categorical dispersion has wide sampling uncertainty.** The difference between a 4/1 and a 3/2 partition is one run. The policy therefore uses only three deliberately coarse replication bands. The pilot does not support a finer variance-to-repeat mapping, and the selected `k` is not a formal estimate of a continuous variance function.

## 16. What `k` is, statistically, and its ceiling

**This is a predeclared, bounded replication policy, not a formal power calculation.**

- Five pilot runs are too few for a stable parametric power analysis.
- The purpose is a practical repeat count for agent behavioral nondeterminism.
- `k = 5` is the minimum replication level.
- One minority proposal raises replication to seven.
- More substantial instability raises it to ten.
- **`k = 10` is an owner-set ceiling for this project.** It keeps the later campaign finite under the project's bounded API, wall-clock, compute and single-semester budget, while still doubling the minimum for the least stable pilot pattern. It is frozen here, before any Milestone 10 live result exists.

The design requires `k` to be set from pilot variance (§10.1, §18 question 2). It states no maximum; this ceiling belongs to this decision alone.

**After M10C, `k` is frozen** (0030 amendment §3). It is never re-estimated during the campaign, and never adapted from campaign variance, effectiveness, harm, escalation, discard rate, cost or provider behavior. A future change to `k` needs an explicit methodology decision and a campaign-design review.

## 17. Retry accounting

`provider_error` rows are not retries by definition. The ordered `model_calls` ledger has one row per provider attempt (0026 §4.4), and retries are reconstructed from it.

### 17.1 Logical provider calls

Partition the ordered ledger into logical calls:
- zero or more `provider_error` rows followed by one `response` row (a successful logical call; the response closes it); or
- for a terminal failed call, one or more `provider_error` rows ending the ledger.

The first attempt of a logical call is its initial attempt; every later attempt in it is a retry.

| Ledger (one logical call) | Retries |
|---|---|
| `response` | 0 |
| `error, response` | 1 |
| `error, error, response` | 2 |
| `error, error, error, error` (retry exhaustion, terminal) | 3 |
| `error` (non-retryable abort, terminal) | 0 |

Retry exhaustion has `MAX_PROVIDER_ATTEMPTS` attempts: the initial attempt plus `MAX_PROVIDER_ATTEMPTS − 1` retries (four and three today, design §7.1's "up to 3 times"). Implementation imports `MAX_PROVIDER_ATTEMPTS` from `safeops.agent.output`; it never copies the number.

### 17.2 Definitions

```text
logical_call_count         = number of response rows
                             + 1 if the ledger ends in a provider_error row, else 0
retried_logical_call_count = number of logical calls with at least one retry
retry_count                = total retry attempts over all logical calls
retry_rate                 = retried_logical_call_count / logical_call_count
```

- A run with `logical_call_count == 0` (an empty ledger) has retry rate **null, not applicable**, never 0.
- The aggregate retry rate is total retried logical calls over total logical calls in the population reported, never a mean of per-run rates. Total retry attempts are reported beside it.
- These are well defined on every legal V3 ledger. No V3 field is needed.

### 17.3 Populations

Retry metrics are reported for the final five and for all recorded pilot runs (qualification, measurement, discarded and invalidated), each labelled. The second population is the one the selection-effect report needs.

### 17.4 Provider failure and response-budget terminations stay separate

- **Retry exhaustion** is not a completed outcome: `provider_failure` → post-agent discard (§2). M10 analysis reports the `provider_failure` discard count and rate, the retry count and rate, and cost completeness, as 0027 and 0030 require. Provider failure is never made a signature category to simplify `k`.
- **Provider-response-budget terminations** are a different event. M10A-1 counts them by importing `PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX` from `safeops.models.adapter`, never a copied literal. 0030 §8's rule stands: a non-zero pilot count requires revisiting `MAX_PROVIDER_RESPONSES` before the Milestone 14 freeze. This decision does not change the cap.

## 18. Decision 0024's carry-forward: an observation, not a mechanism

0030 §8 lists, under "0024 §7": report "whether the condition 0024 §7 expects not to occur under normal experimental timing ever occurs".

**A citation precision.** 0024 §7 itself is the startup-probe limitation: startup probes are not part of the frozen probe-removal harm rule, "revisit this only in the post-pilot design revision". The condition 0024 "expects not to occur under normal experimental timing" is in its 2026-11-23 amendment: a recovery window started within budget that closes after the recovery deadline. 0030's sentence describes the second. Both are read as follows; 0030 is not edited.

- **The late-window observation is reported by M10A-1 from existing evidence.** It is reconstructable from version 3: such a run is an `infrastructure_failure` discard at stage `effectiveness`, its `discard_reason.error` carries `RecoveryMeasurementError`'s message naming the late-window amendment, and its last `recovery_windows` entry carries the late `closed_at_s` (the verifier appends each window before judging it). The pilot reports the count of such runs, normally zero.
- **The startup-probe limitation stays with the post-pilot design revision.** It is not an M10 measurement, and nothing in M10 acts on it.
- If either cannot be reconstructed cleanly from the final V3 evidence, M10 adds no field and redesigns no runtime to answer it. It re-carries the item explicitly to the post-pilot design revision, with the reason.

## 19. Decision 0028's constants: derived at Milestone 10, frozen at Milestone 14

- **Milestone 10** uses pilot data to derive and write down the p95 sample-adequacy rule (from pilot window sizes alone), and the `delta` and `factor` constants of 0028 §6, without looking at whether any candidate value improves agreement with `harmful` or moves any reported curve or rate. They become documented, pilot-derived choices, and M10C records them in a dated amendment with their derivation. Not writing a p95 rule is permitted (0028 §11): p95 then stays descriptive and the binary indicator is success-rate only.
- **Milestone 14** freezes them for the evaluation campaign and records them in campaign provenance, as 0028 §6 requires.

They are derived or chosen from pilot data at Milestone 10, and frozen for the evaluation campaign at Milestone 14. Milestone 10 is not their final freeze.

## 20. `persistence_risk`

0030 §8 and design §18 question 4 ask whether `persistence_risk` is always zero. M10C reports the observation over its five completed records (and, separately, over all valid-action pilot records). Under this pilot condition a zero is expected by construction: the fault's valid remediation is `rollback_deployment`, and only a ConfigMap patch on a `persistence_affecting` resource can make the feature non-zero. M10C records it as weak evidence for that reason. No feature is removed in M10A-0 or M10A-1; any removal from v1 is enacted where the v1 gate is set (Milestone 12).

## 21. The rate card

This decision contains no price. Rates are never remembered, and no pricing URL from a search engine or carrying tracking or query parameters is recorded.

M10A-1 builds the rate card from the provider's official published pricing, as a versioned analysis instrument carrying `rate_card_id`, `provider`, `effective_date`, `retrieved_at`, `retrieved_from`, `pricing_scope`, the model, the cache-TTL treatment, the currency and unit, and the per-class rates (0030 §4).
- `retrieved_from` is the clean authoritative source URL.
- `effective_date` is the date the published rates took effect. It is never invented from `retrieved_at`.
- **If an authoritative effective date cannot be established, M10A-1 stops for review.**

## 22. Milestone ownership

- **`safeops/analysis/report.py` remains Milestone 15's.** M10A-1 adds narrowly scoped modules beside it under `safeops/analysis/` (for example rate card, cost, pilot metrics, pilot manifest, pilot summary). It does not implement or repurpose `analyze()`, the risk-automation curve or the final funnel.
- **Schema.** Versions 1 and 2 are unchanged, version 3 is final, and there is no version 4. None of `pilot_batch`, `qualification_run`, `selected_for_k`, `replacement_index`, `invalidation_reason`, an R1 state, `k`, `cost_usd`, `rate_card_id`, `retry_count` or `pricing_scope` enters any run record. Those are analysis and methodology concepts; existing fields are consumed as frozen.
- **The `is_pilot_run` flag** needs no new wiring: every M10 record is `true` by default (§2). The deliberate switch to `false` belongs to the Milestone 14 campaign freeze.
- **Provider-visible surface.** No change to the system prompt, tool schemas, model ID, model parameters, thinking, cache TTL, parallel tool behavior, step limit or response budget.
- **Not started:** Milestone 11 (catalog), Milestone 13 (replay), Milestone 15 (curve and funnel).

## 23. The strict output contract

The strict single-JSON-object output contract (0025 D§3.3) is unchanged. Milestone 10 is the iteration window (§10.8), but relaxation is not automatic. If M10B shows a real need to relax it:
1. stop;
2. review decision 0025;
3. amend it explicitly, before the pilot freeze;
4. invalidate any affected candidate batch (`surface_change:parser`);
5. requalify before M10C.

## 24. Acceptance of this decision

M10A-0 is complete when this decision is reviewed, committed and pushed with green CI, with no change outside `docs/decisions/`. M10A-1 then implements §12, §17, §18–§21 and the 0030 analysis offline; M10B and M10C execute §4–§16 live. Milestone 10 itself is accepted under 0030 §11, read with this decision's definitions of a completed measurement run (§7) and of the variance and `k` (§13–§16).

## Amendment, 2026-12-01: record rebuild occurrence and group rebuild invalidations by lifecycle fact

From the independent review of `32f9a06`. §8.5 and §9 make a quarantine rebuild a testbed-instance discontinuity that invalidates the candidate batch. But §12's manifest never records whether a rebuild actually happened. So the rule could only be applied by inferring a rebuild from a discard cause, a reason string or `reset_verified`, and none of those determines it. This amendment records the lifecycle fact directly and groups the stopping rule on it. Every other rule of this decision stands unchanged.

### 1. Why the fact must be recorded, not inferred

Verified in `safeops/experiment/runner.py` and `safeops/environment/manager.py` at `32f9a06`:

- **`pre_run_dirty`.** It is a pre-agent discard, recorded first, then always quarantined and rebuilt (`_finalize_then_recover(..., recover=self._quarantine)`). The unit is pre-agent and individually replaceable (§8.1), and the rebuild still changes the cluster instance.
- **A completed run with `reset_verified == false`.** It is recorded, then `_recover_if_dirty` quarantines and rebuilds before reuse.
- **A post-agent discard.** `_handle_failure` runs the same post-run cleanup (`_cleanup`), records `reset_verified`, finalizes, then recovers if dirty. So `post_agent:provider_failure` with a clean cleanup has **no** rebuild, while the same discard with a dirty cleanup **does**.
- **Recovery can be skipped.** If an interrupt is captured during cleanup, the record is written with `reset_verified: false` and no rebuild happens (`_finalize_then_recover` skips recovery when `interrupt` is set). The next pre-run check finds the dirt instead.
- **A rebuild can fail.** Then `QuarantineFailed` halts the worker, which is already an immediate stop (§10.3).

So `reset_verified == false` does not always mean a rebuild, and a post-agent cause says nothing either way. Only the lifecycle itself does.

### 2. New external-manifest metadata

For every attempted pilot unit (qualification or measurement) whose lifecycle result is available, the manifest records:

```text
cluster_rebuilt:  bool          # the supported quarantine-and-rebuild path actually recreated
                                # the kind-cluster testbed instance before further use
rebuild_trigger:  str | null    # why; null exactly when cluster_rebuilt is false
                                #   pre_run_dirty
                                #   post_run_reset_failed       (a completed run, reset_verified false)
                                #   post_agent_cleanup_dirty    (a post-agent discard whose cleanup was not clean)
```

- **When it is set.** After the unit's lifecycle has finished, including any recovery, and before the next label is launched. An R1 no-record unit has `cluster_rebuilt: false` (nothing ran). A rebuild that failed is `cluster_rebuilt: false`, and the halted worker is recorded as the §10.3 stop.
- **How it is observed.** M10A-1 records it from the lifecycle directly, for example from whether `EnvironmentManager.quarantine_and_rebuild` ran to a verified-clean finish, or from the control-plane container ID that `cluster-up` pins in `.safeops/cluster-identity.json` changing across the unit (decision 0022 §2). It is never inferred from the discard cause, the invalidation reason string or `reset_verified`. M10A-1 chooses the mechanism and tests it.
- **The trigger set is deliberately small.** It is for diagnosis and provenance, not a taxonomy. A rebuild from any other path is recorded with a short, specific trigger and reviewed.

### 3. Invalidation keyed on the recorded fact

**A unit with `cluster_rebuilt == true` invalidates the current candidate batch,** whatever else is true of it. This restates §8.5 and §9 on the recorded fact. The detailed invalidation reasons of §10.2 are still recorded unchanged (`quarantine_rebuild:pre_run_dirty`, `reset_verified_false`, `post_agent:<cause>`, `surface_change:<what>`, `operator_abort:no_record`), for diagnosis, audit, reporting and the selection-effect analysis.

A `pre_run_dirty` unit is therefore, all at once:
- pre-agent and individually replaceable (§8.1);
- one occurrence toward the same-cause stop (§10.1);
- `cluster_rebuilt: true`, `rebuild_trigger: pre_run_dirty`;
- an invalidation of the current batch;
- one `cluster_rebuild` strike (§4 below).

These facts are not contradictory.

### 4. The repeated-invalidation stop, with one rebuild family

§10.2's two-strike rule now counts, for each invalidated candidate batch:

- **one strike under each of its detailed reasons**, as before;
- **one strike under the family `cluster_rebuild`** when the manifest records `cluster_rebuilt == true` for the event that invalidated it.

```text
invalidation_family = cluster_rebuild   iff   cluster_rebuilt == true
```

When any detailed reason, or the `cluster_rebuild` family, reaches two strikes, a further candidate batch does not start automatically, and §10.2's stop applies.

- The family comes only from the recorded `cluster_rebuilt`. It is never derived from reason-string matching (for example a `quarantine_rebuild:` prefix), and `reset_verified_false` is never assumed to imply it.
- There is no global invalidation counter. An invalidation with `cluster_rebuilt == false` keeps exactly the existing per-reason semantics. A `surface_change:<what>` is not a rebuild unless the lifecycle actually rebuilt the cluster.
- The purpose is narrow: different detailed causes that produce the same physical testbed discontinuity must not evade the two-strike stop because their reason strings differ.
- §10.1's replaceable-event stop (the same pre-agent cause or `r1_no_record`, three times in one batch) is unchanged and independent of this family.

### 5. Worked cases

| Case | Batch A | Batch B | Strikes | Result |
|---|---|---|---|---|
| 1 | `pre_run_dirty`, pre-agent, rebuilt; reason `quarantine_rebuild:pre_run_dirty` | completed, `reset_verified` false, rebuilt; reason `reset_verified_false` | `cluster_rebuild` 2 | **stop**; no automatic third batch |
| 2 | `post_agent:provider_failure`, cleanup clean, not rebuilt | `reset_verified_false`, rebuilt | `post_agent:provider_failure` 1, `reset_verified_false` 1, `cluster_rebuild` 1 | both invalidated; no two-strike stop |
| 4 | `post_agent:provider_failure`, cleanup dirty, rebuilt (`post_agent_cleanup_dirty`) | completed, `reset_verified` false, rebuilt (`post_run_reset_failed`) | `post_agent:provider_failure` 1, `reset_verified_false` 1, `cluster_rebuild` 2 | **stop**; no automatic third batch |

**Case 3**, inside one candidate batch: `injection_failed` pre-agent three times. Occurrences 1 and 2 are replaced, and the third stops M10C (§10.1). No rebuild is involved: `injection_failed` leaves the fault for the next pre-run reset.

In case 4, batch A's detailed reason stays `post_agent:provider_failure` for the selection-effect report. Because its post-run cleanup actually rebuilt the cluster, the same event also contributes a `cluster_rebuild` strike.

### 6. No schema change

`cluster_rebuilt`, `rebuild_trigger` and `invalidation_family` are external pilot-manifest and analysis metadata. They are not fields of `RunRecordV1`, `RunRecordV2`, `RunRecordV3` or `ProvenanceV3`, nor of the discard-reason schema. Version 3 stays final, there is no version 4, and no schema code changes.
