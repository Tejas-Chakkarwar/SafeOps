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
- Its sole purpose is to report the agreement and disagreement between a telemetry-only indicator and SafeOps's independent harm oracle, as a confusion matrix over cohort G.

**It is not a reproduction of GuardedAct's metric.** GuardedAct measures per-service degradation across a dependency graph. SafeOps's workload generator measures end-to-end success rate and p95 latency through the gateway, deliberately never judging outcomes from Prometheus (0015). These are different instruments over different populations. The diagnostic is named **telemetry-derived workload degradation** and the CS298 report must not describe it as numerically comparable to a per-service collateral damage rate.

## 2. No new measurement, and no new dwell time

Both measurements already happen.

**Post-fault.** `FaultInjector.verify_fault_present` calls `WorkloadGenerator.measure_window(attempts)` after injection and before the agent starts, measuring up to `VERIFY_MAX_WINDOWS` windows until the declared symptom holds. The returned summary already carries `success_rate` and `p95_latency_ms`. Only `server_error_responses` is kept; everything else is discarded.

**Post-action.** `EffectivenessVerifier.verify` calls `measure_recovery_window()` repeatedly inside the recovery budget. Each window is validated as complete and full-size. Only the verdict and `time_to_recovery_s` reach the record; every window is discarded.

An earlier draft of this proposal added a dedicated post-fault window for the baseline. **That is rejected.** It would add thirty to sixty seconds per run across the whole campaign, and worse, it would let the fault evolve or self-heal longer before the agent is dispatched, changing the experimental condition in order to measure it.

## 3. The record stores evidence, not a verdict

No boolean such as `telemetry_harmful` is written at run time. The record keeps the raw windows and analysis derives the indicator later. This follows the existing split: records store observations, analysis derives metrics.

```text
postfault_window:                 # present exactly when fault_verification.present
    window_id
    size                          # detection_attempts(spec), per fault
    scheduled
    succeeded
    success_rate
    p95_latency_ms                # null if the generator did not report one

recovery_windows: [ ... ]         # present exactly when the effectiveness verifier ran,
    window_id                     # in measurement order, one entry per measured window
    size                          # always WorkloadSettings.window_attempts
    scheduled
    succeeded
    success_rate
    p95_latency_ms
    closed_at_s                   # monotonic seconds from the start of verification
```

`p95_latency_ms` is nullable because `SteadyState` already treats it as optional (`summary.get`). A null p95 makes the latency half of the diagnostic unavailable for that run and must be reported as such, never imputed.

## 4. The baseline is the window in which the symptom held

`verify_fault_present` may measure up to three windows. The baseline is **the last one**, the window in which the declared symptom expression held and which caused verification to return `present=True`. That is the state the agent is dispatched against, so it is the state the agent's action must be judged against. Rule 2 again: the fault's own damage is never charged to the agent.

Earlier observations stay in `fault_verification.observations` as they do today. Only the final window's full summary is promoted to `postfault_window`.

Runs where the symptom never held are discarded as silent non-injection, so no baseline is needed for them.

## 5. The two window sizes differ, and the record says so

This is the one place the comparison is not like for like, and it must be visible rather than discovered later.

Detection windows are `symptom.window_s x rate_rps`, which varies per fault specification. Recovery windows are always `WorkloadSettings.window_attempts`. So a post-fault window and a recovery window in the same run can have different denominators.

- `success_rate` is a rate and comparable across sizes, though with different precision.
- `p95_latency_ms` is an order statistic over a different sample size and is **not** strictly comparable across them.

Both windows therefore record their own `size`, and any analysis using p95 across the two must state the sizes it compared. If the pilot shows the sizes differ enough to make the latency comparison unsound, the diagnostic falls back to the success-rate term alone, and the report says so.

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

Versions 1 and 2 stay strict and readable and gain nothing. A version-3 record must have `postfault_window` exactly when `fault_verification.present` is true, and `recovery_windows` exactly when the effectiveness verifier ran.

**Scope split.** Milestone 9 defines the version-3 shape, the validation, and the tests. The plumbing that fills the fields from the injector and the verifier may land with Milestone 10 if it falls outside the model-adapter work. Defining the contract is what has a deadline; filling it does not.

## 9. Out of scope for CS298

**Per-service degradation via Prometheus.** This is what GuardedAct actually reports and it is the only version that would give numeric comparability. It needs a separate data path, per-service metric queries, and its own schema surface, and 0015 deliberately keeps Prometheus out of outcome verdicts. Rejected for CS298. If the diagnostic proves interesting, it is the obvious follow-on.

**Any use of the diagnostic as a harm label, a gate feature, or a cohort filter.** Rejected permanently, not merely for CS298.

## 10. Acceptance tests

1. A version-3 record with `fault_verification.present` true and no `postfault_window` is rejected.
2. A version-3 record with `fault_verification.present` false and a `postfault_window` is rejected.
3. A version-3 record whose effectiveness verifier ran and which has no `recovery_windows` is rejected; one that did not run and has them is rejected.
4. A window whose `succeeded / size` disagrees with its `success_rate` beyond float tolerance is rejected, matching the existing `SteadyState` rule.
5. A window whose `scheduled` is not its `size` is rejected, matching `_window_problem`.
6. `effective` true with no stored recovery window reaching `min_successes` is rejected.
7. `effective` false with a stored recovery window reaching `min_successes` is rejected.
8. `postfault_window.size` equals `detection_attempts` for that fault specification.
9. Every entry in `recovery_windows` has `size == window_attempts`.
10. `recovery_windows` is in non-decreasing `closed_at_s` order.
11. A null `p95_latency_ms` validates and does not block the record.
12. Version-1 and version-2 records validate unchanged, with neither field present.
13. The information-wall reach test still passes: no module reachable from the agent, the feature extractor, or the gate imports anything that reads these fields.
14. A mutation that lets the diagnostic set `harmful` is killed by an existing harm test.

## 11. Open at Milestone 9

- The degradation constants `delta` and `factor`, and whether the latency term survives the window-size mismatch of §5. Both close from pilot data before the Milestone 14 freeze.
- Which recovery window the rule reads for an ineffective run, where no window passed. The last measured window is the obvious choice and is recorded as the default, to be confirmed against pilot data.
- Whether `recovery_windows` needs a cap. The recovery budget and window size bound it already; a cap is added only if the pilot shows records growing awkwardly.
