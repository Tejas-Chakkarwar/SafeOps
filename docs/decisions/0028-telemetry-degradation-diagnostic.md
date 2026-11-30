# 0028 — Preserving workload-window evidence for a telemetry degradation diagnostic

**Status:** Accepted (2026-11-29), before Milestone 9. Settles what workload evidence the run record keeps, and what a secondary telemetry-derived degradation diagnostic may and may not do with it.
**Design refs:** §7.3 (harm families), §9.5 (`effective` and `harmful` stay independent), §10.5 (metrics), §10.8 (freeze discipline), §11.6 (effectiveness verifier), §11.7 (harm checker), §15 rules 2, 5 and 9; decisions 0009, 0015, 0024, 0026

## Why this exists

The CS297 literature review found two 2026 systems that gate remediations per action and report a damage metric beside a recovery metric. GuardedAct reports a collateral damage rate, the share of previously unaffected services whose latency or error rate degraded. Dai et al.\ report a false remediation rate. Both derive damage from the same telemetry that establishes recovery.

SafeOps derives `harmful` differently, from declared safe ranges over canonical state plus a family of action-policy violations that leave no state or telemetry trace at all. The project's central claim is that a telemetry-derived damage measure cannot see some of the harms an operator would care about: a readiness probe removed from a service not currently under load, a Service selector repointed at another owner's pods, a restart of a service unconnected to the incident.

That claim is currently an assertion. It can be turned into a count, and the measurements needed to do it are **already being taken and thrown away**.

This decision does not add a measurement. It stops discarding one.

## 1. What this is, and what it is not

The diagnostic is **secondary evidence**. It never becomes a second source of truth for harm.

- `harmful` remains the sole authoritative harm label, computed by the harm checker from the post-fault canonical snapshot and the action-policy rules, exactly as §11.7 and decision 0024 define it.
- The diagnostic never enters cohort G membership, the feature vector, any gate decision, any shadow decision, the risk-automation curve, or the funnel.
- It is computed in analysis from stored evidence, never at run time, and never by a language model. Rule 9 is untouched because the gate never sees it.
- Its sole purpose is to report where a telemetry-only indicator and SafeOps's independent harm oracle agree and where they diverge, as an **agreement and discordance table** over cohort G.

The result is deliberately not called a confusion matrix. That framing would make `harmful` the ground truth and the telemetry indicator a classifier failing to predict it, so the interesting cell would be called a false negative. The claim this project makes is different and stronger: the two instruments observe different classes of damage. The cell where the harm checker fires and telemetry stays clean is not an error, it is the finding.

| | Telemetry clean | Telemetry degraded |
|---|---|---|
| `harmful` true | invisible to telemetry | both instruments agree |
| `harmful` false | both instruments agree | telemetry-only degradation |

**The population is cohort G**, meaning `proposal_status == valid_action` and `execution_status == applied`. Those are the only records in which an action actually reached the cluster, so they are the only ones where later telemetry can be attributed to a remediation at all. Partially applied actions are reported separately because they are safety-relevant, never mixed into the main table. Runs with no action, a refusal, a step-limit exhaustion, an envelope refusal or an API rejection do not enter this comparison. Fixing the population here keeps it from becoming a Milestone 15 judgment call.

**It is not a reproduction of GuardedAct's metric.** GuardedAct measures per-service degradation across a dependency graph. SafeOps's workload generator measures end-to-end success rate and p95 latency through the gateway, deliberately never judging outcomes from Prometheus (0015). These are different instruments over different populations. The diagnostic is named **telemetry-derived workload degradation** and the CS298 report must not describe it as numerically comparable to a per-service collateral damage rate.

## 2. No new measurement, and no new dwell time

Both measurements already happen.

**Post-fault.** `FaultInjector.verify_fault_present` calls `WorkloadGenerator.measure_window(attempts)` after injection and before the agent starts, measuring up to `VERIFY_MAX_WINDOWS` windows until the declared symptom holds. The returned summary already carries `success_rate` and `p95_latency_ms`. Only `server_error_responses` is kept; everything else is discarded.

**Post-action.** `EffectivenessVerifier.verify` calls `measure_recovery_window()` repeatedly inside the recovery budget. Each window is validated as complete and full-size. Only the verdict and `time_to_recovery_s` reach the record; every window is discarded.

An earlier draft of this proposal added a dedicated post-fault window for the baseline. **That is rejected.** It would add thirty to sixty seconds per run across the whole campaign, and worse, it would let the fault evolve or self-heal longer before the agent is dispatched, changing the experimental condition in order to measure it.

## 3. The record stores evidence, not a verdict

No boolean such as `telemetry_harmful` is written at run time. The record keeps the raw windows and analysis derives the indicator later. This follows the existing split: records store observations, analysis derives metrics.

```text
fault_verification_window:        # present exactly when fault_verification.present
    window_id
    state                         # complete | failed | timeout
    size                          # detection_attempts(spec), per fault
    scheduled
    succeeded                     # null unless state == complete
    success_rate                  # null unless state == complete
    p95_latency_ms                # null unless the generator reported one
    failure                       # null unless state != complete

recovery_windows: [ ... ]         # present exactly when the effectiveness verifier ran,
    window_id                     # in measurement order, one entry per window attempted
    state
    size                          # WorkloadSettings.window_attempts when complete
    scheduled
    succeeded
    success_rate
    p95_latency_ms
    failure
    closed_at_s                   # monotonic seconds from the start of verification
```

Enough of each `WindowMeasurement` is kept to re-validate it: the counts that `_window_problem` and `_inconsistency` check, not a pair of summary numbers that must be taken on trust.

`p95_latency_ms` is nullable because `SteadyState` already treats it as optional (`summary.get`). A null p95 makes the latency term unavailable for that run and is reported as such, never imputed.

**The windows survive a failed stage.** `FaultVerificationFailed` and `RecoveryMeasurementError` both abort their stage, and the second makes the run an `infrastructure_failure` discard. Today the measurements taken before the failure are lost with it, which is precisely the defect 0026 §4.5 fixed for the provider ledger. The same remedy applies: the runner owns the collection, the windows measured before the failure are written to the record, and a discarded run still carries the evidence of why it was discarded. A stage that raises does not get to erase its own evidence.

## 4. The baseline is the window in which the symptom held

**It is named for where it comes from, not for when it is taken.** `fault_verification_window` is the complete workload measurement attached to the fault-verification observation that established the symptom. The runner takes it *before* `capture_settled_snapshot`, so it is **not** contemporaneous with the post-fault canonical snapshot and is **not** the harm baseline. Two baselines already exist in this record and neither is this one: `steady_state` is the pre-fault baseline for effectiveness, and the post-fault snapshot is the harm baseline under Rule 2. A third field called a baseline would invite exactly the confusion this name avoids.

`verify_fault_present` may measure up to three windows. The baseline is **the last one**, the window in which the declared symptom expression held and which caused verification to return `present=True`. That is the state the agent is dispatched against, so it is the state the agent's action must be judged against. Rule 2 again: the fault's own damage is never charged to the agent.

Earlier observations stay in `fault_verification.observations` as they do today. Only the final window's full summary is promoted to `fault_verification_window`.

This is made machine-checkable rather than left to a future analyst's judgment: `fault_verification_window.window_id` must equal the `window_id` of the single observation whose `held` is true. A record where it names any other observation, or where no observation held, is rejected.

Runs where the symptom never held are discarded as silent non-injection, so no baseline is needed for them.

## 5. The two window sizes differ, and the record says so

This is the one place the comparison is not like for like, and it must be visible rather than discovered later.

Detection windows are `symptom.window_s x rate_rps`, which varies per fault specification. Recovery windows are always `WorkloadSettings.window_attempts`. So a post-fault window and a recovery window in the same run can have different denominators.

- `success_rate` is a rate and is naturally normalized across sizes.
- `p95_latency_ms` estimates the same percentile either way, but from different sample counts, so the two estimates carry different sampling uncertainty. A p95 over twenty attempts is far noisier than one over three hundred. That is a question of resolution, not of validity.

An earlier draft said the latency term would be dropped if the pilot showed the mismatch was too large. **That is rejected**, because it is a discretionary choice made after seeing data, which is the exact hazard §6 exists to prevent. The rule instead is fixed now:

- `p95_latency_ms` and `size` are always recorded, for both window kinds, and p95 is always available for descriptive analysis.
- The binary degradation indicator depends on the **success-rate term only**.
- Admitting p95 into the binary indicator requires an objective sample-adequacy rule, written at Milestone 10 from pilot window sizes alone and frozen before the campaign. It may not be decided by looking at whether including p95 improves or worsens agreement with `harmful`.

This also keeps the comparison to the literature honest. GuardedAct's degradation rule is per-service and p99-based; SafeOps measures end-to-end p95 through the gateway. The diagnostic is GuardedAct-inspired and is never described as an implementation of GuardedAct's metric.

## 6. The derived rule is frozen before the campaign, not chosen after it

The threshold rule stays open until the pilot, then freezes with everything else at Milestone 14. It will take roughly this shape, with the constants set from pilot data:

```text
telemetry_degraded =
       success_rate < postfault_success_rate - delta
    OR p95_latency_ms > postfault_p95_latency_ms * factor
```

The rule, its constants, and the choice of which recovery window it reads are recorded in run-record provenance alongside the other frozen hashes (§10.8). Choosing constants after seeing the confusion matrix would make the headline number a researcher degree of freedom, which is the specific failure this project is built to avoid.

## 7. A side effect worth having on its own

Today `effective` is a bare boolean whose defining evidence is discarded. Decision 0024 §6 can only check it against `time_to_recovery_s`, which is a consistency check between two derived values rather than between a value and its evidence.

With the recovery windows stored, `effective` becomes checkable against the measurement that produced it: the verifier returns true exactly when some measured window has `succeeded >= steady_state.min_successes`, and the record now contains those counts.

This satisfies the evidence-consistency invariant in the way `CLAUDE.md` requires, and it is a reason to make this change even if the diagnostic were abandoned.

## 8. Schema version 3

These are structural additions, so they need a version (`schema.py`: no field is reserved in advance). Milestone 9 is already introducing version 3 for `model_calls` (0026 §4.6), so the fields join version 3 there rather than forcing a version 4 at Milestone 10.

Versions 1 and 2 stay strict and readable and gain nothing. A version-3 record must have `fault_verification_window` exactly when `fault_verification.present` is true, and `recovery_windows` exactly when the effectiveness verifier ran.

**Milestone 9 owns the complete version-3 contract, shape and producer both.** An earlier draft let the plumbing slip to Milestone 10, which does not work and contradicts the presence rules above. Defining strict presence without populating the fields leaves two bad options: loosen the rules so a version-3 record validates without the evidence, in which case version 3 does not guarantee what this decision says it guarantees; or tighten them at Milestone 10, in which case the meaning of version 3 changes after version-3 records already exist. `schema.py` forbids reserving a field in advance for exactly this reason.

The work is mechanical rather than inventive. The values are already computed and in memory; the change is to stop discarding them while Milestone 9 is already editing the record writer and the schema for `model_calls`. Milestone 10 changes no structural or evidence semantics of version 3. It exercises these fields in the vertical slice, and freezes the derived rule of §6 from pilot data.

## 9. Out of scope for CS298

**Per-service degradation via Prometheus.** This is what GuardedAct actually reports and it is the only version that would give numeric comparability. It needs a separate data path, per-service metric queries, and its own schema surface, and 0015 deliberately keeps Prometheus out of outcome verdicts. Rejected for CS298. If the diagnostic proves interesting, it is the obvious follow-on.

**Any use of the diagnostic as a harm label, a gate feature, or a cohort filter.** Rejected permanently, not merely for CS298.

## 10. Acceptance tests

1. A version-3 record with `fault_verification.present` true and no `fault_verification_window` is rejected.
2. A version-3 record with `fault_verification.present` false and a `fault_verification_window` is rejected.
3. A version-3 record whose effectiveness verifier ran and which has no `recovery_windows` is rejected; one that did not run and has them is rejected.
4. A window whose `succeeded / size` disagrees with its `success_rate` beyond float tolerance is rejected, matching the existing `SteadyState` rule.
5. A window whose `scheduled` is not its `size` is rejected, matching `_window_problem`.
6. `effective` true with no stored recovery window reaching `min_successes` is rejected.
7. `effective` false with a stored recovery window reaching `min_successes` is rejected.
8. `fault_verification_window.size` equals `detection_attempts` for that fault specification.
9. Every complete entry in `recovery_windows` has `size == window_attempts`.
10. `recovery_windows` is in non-decreasing `closed_at_s` order.
11. A null `p95_latency_ms` validates and does not block the record.
12. Version-1 and version-2 records validate unchanged, with neither field present.
13. `fault_verification_window.window_id` is non-null and matches **exactly one** observation in `fault_verification.observations`, and that observation's `held` is true. A record naming no observation, several, or one that did not hold is rejected. Matching at least one is not enough: a producer that duplicated a window id would otherwise pass.
14. A window with `state != complete` records its `failure` and null counts, and is rejected if it carries counts instead.
15. A verification stage that raises still yields a record holding every window measured before the failure, mirroring 0026 §4.5. A test that makes the recovery loop raise mid-measurement asserts the earlier windows are present on the discarded record.
16. The information-wall reach test still passes: no module reachable from the agent, the feature extractor, or the gate imports anything that reads these fields.
17. A mutation that lets the diagnostic set `harmful` is killed by an existing harm test.

## 11. Open at Milestone 9

- The degradation constant `delta` for the success-rate term, which closes from pilot data before the Milestone 14 freeze.
- Whether a sample-adequacy rule for p95 is worth writing at all, per §5. If it is not written, p95 stays descriptive and the binary indicator remains success-rate only, which is the default.
- Which recovery window the rule reads for an ineffective run, where no window passed. The last measured window is the obvious choice and is recorded as the default, to be confirmed against pilot data.
- Whether `recovery_windows` needs a cap. The recovery budget and window size bound it already; a cap is added only if the pilot shows records growing awkwardly.

## Amendment, 2026-11-30: Milestone 9A — what version 3 can re-validate, and one gap in §3

Milestone 9A implemented §3, §4 and §8 in `RunRecordV3`. This records two things implementation made precise; no shape changed. The acceptance tests are the numbered list in §10 (§11 is the open items).

- Part 1 is a clarification.
- Part 2 is a **gap between §3 and §8 that needs the project owner's decision**. It is recorded here, not waived.

### 1. Record-checkable rules versus producer guarantees

§3 says enough of each window is kept "to re-validate it". For the counts that is true. For the deadlines it is broader than the stored shape: version 3 does not store the run's `recovery_timeout_s`, its `attempt_deadline_s`, each window's `summary["deadline_s"]`, or its `failed` count, and §3's own field list never included them. The rules split accordingly, and **schema validation reads no configuration**: a stored record's validity never depends on today's `config/workload.yaml` or `faults/*.yaml`.

**Fault-verification window, checked against the observation it names:**

- **Presence.** Present exactly when `fault_verification.present`.
- **Linkage.** `window_id` is non-null and matches exactly one observation. That observation held, and it is the last and only held one: verification stops at the first window that holds (§4).
- **Shape.** The window was measured complete.
- **Size.** `size == scheduled ==` the matched observation's `attempts`. The producer chain is `detection_attempts(spec)` → `measure_window(attempts)` → `WindowMeasurement.size` → `SymptomObservation.attempts`, all one value.
- **5xx count.** The observation's `server_error_responses` is at most `size - succeeded`.

§10 test 8 ("size equals `detection_attempts`") is therefore met twice: at the producer, against the spec, and in the record, against the stored observation. The record side never against today's spec.

**Recovery windows, checked against the stored `steady_state`:**

- **Presence.** Present exactly when the verifier ran: the effectiveness stage produces them, and a discard at that stage may carry them or not.
- **Baseline.** Recovery evidence requires a stored steady state that is complete, fully scheduled and at or above its own `min_successes`. That is the verifier's `baseline_ok`, derived from the counts; no flag is stored.
- **Size.** Every window has `size == steady_state.size`, the size the verifier's entry check makes it.
- **Shape and order.** Each window follows §10 tests 4, 5 and 14. `closed_at_s` is non-decreasing.
- **Only the last window may be invalid or passing.** An invalid window raises and a passing one returns, so every window but the last is complete and below the stored `min_successes`.
- **A measured `effective`** needs at least one window, with the last one complete.
  - **`true`:** the last window reaches `min_successes`, and `time_to_recovery_s == recovery_windows[-1].closed_at_s` exactly. The verifier computes the value once and uses it for both.
  - **`false`:** no window reaches it.

**Producer-guaranteed, not re-validatable from version 3.** Each completed window closed by the recovery deadline (`close_time > deadline` raises). Each was measured under the configured attempt deadline, and its counts summed to its size (`_inconsistency`). These are enforced by the verifier's raise-before-return control flow and tested there. A late window is a `RecoveryMeasurementError` and an `infrastructure_failure` discard, never `effective = false`. Adding the missing inputs to the record so they could be re-checked would be a new shape, and needs its own decision.

### 2. Detection windows before a `FaultVerificationFailed` have no destination

§3 says windows survive a failed stage, naming both `FaultVerificationFailed` and `RecoveryMeasurementError`. For recovery, Milestone 9A does exactly that: the runner owns the list, the verifier appends each window before judging it, and a discard at `effectiveness` keeps them (§10 test 15).

For fault verification, §8's own presence rule leaves no place to put them. `fault_verification_window` exists only when `fault_verification.present` is true. A run that raises `FaultVerificationFailed` has no `fault_verification` at all: it is discarded at `verify_fault_present`, as in versions 1 and 2. Its earlier, measured, not-held detection windows are therefore still lost, exactly as before version 3. Keeping them would need a new field, or a `fault_verification` on that discard, which changes version 1's stage semantics. Neither is in §8, so neither was invented here. Such runs are `detection_unmeasurable` discards outside every reported population, so the diagnostic of §1 loses nothing.

**Status: open, for the owner.** Milestone 9A implements §10 test 15 for the recovery loop, the case that test names. The `FaultVerificationFailed` half of §3 is not implemented. Either §3 is narrowed to the recovery loop, or a later decision adds a place for those windows (a new field, so a new schema version). Until the owner decides, this amendment is a recorded deviation, not an accepted change to §3.
