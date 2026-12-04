# 0038 — Milestone 11B-4a implementation resolutions

**Status:** Accepted (2026-12-03). The owner directed these after an adversarial review of the M11B-4a commit (`4d2b157`), before any Milestone 11 live data, cluster rebuild, M11B-4b or M11B-4c pass. They are implementation resolutions of decisions 0033 (§6.3, §7.7, §14, §16) and 0034 (§3.4, §6, §9): where those leave a reading open, this records the one the code takes.

**What it changes:** nothing in the catalog, a target, a variant, a value, a seed, the common verification and alert contract, the attribution conditions, RBAC, the shared infrastructure, `k`, or any version 1–3 record's meaning. Decisions 0033–0037 are not edited.

**Design refs:** §5, §11.2, §11.8, §15 Rules 1, 8 and 12. **Decisions:** 0015, 0017 §1, 0033, 0034, 0035 §3, 0037 §3.

## 1. The injection is checked against its spec and seed when it returns

0034 §3.4 makes the writer check the injected variant against the spec and the seed before anything is written. Checked only there, a contradicting injection result would run through the agent, the provider, the gate and the executor, and then leave no record at all: its trajectory and provider ledger would be lost (R2; 0034's amendment, "failed attempts leave evidence").

- **The same check runs at stage `inject`,** as soon as the injector returns (`ExperimentRunner._require_consistent_injection`, the writer's `injected_fault_problems`):
  - the spec is the unit's fault, and the seed the unit's;
  - `variant_index` is in range, and is `variant_for(unit.fault_seed)`;
  - `variant_id` and the variant, its mechanism and every parameter (type included), are `spec.variants[variant_index]`'s;
  - the backends that ran are the mechanism's (0034 §3.3);
  - the injection was given this run's canonical id, and any Chaos object is named from it (0033 §14).
- **A contradiction is a pre-agent discard,** `injection_failed` at stage `inject`. The harness produced a result it can't stand behind, so the fault isn't recorded as injected. What was applied is left for the next run's pre-run reset (0015).
- **The writer keeps its check** as the last line, before anything is written.

## 2. A4's injected-fault evidence

0033 §6.3 (A4): "the harness reads the injected NetworkChaos as applied to the postgres pod". 0035 §3 reads it as the owners of the delayed pods: all of them, and only them.

- **The source is Chaos Mesh's own record** of the run's NetworkChaos, read back at stage `alert`: every `status.experiment.containerRecords` entry whose `phase` is `Injected`, whatever its selector key. Its id is `<namespace>/<pod>`. The configured selector is not the source: it says what was asked, not what was delayed.
- **Pods resolve to services through ownerReferences,** as the snapshot resolves them (`snapshot.pod_owners`), never through labels.
- **What doesn't resolve never passes for the dependency.** A record in another namespace, or a pod the harness can't resolve, keeps a label of its own.
- **Fail-closed.** A status the harness can't read as Chaos Mesh writes it, not yet reconciled or malformed, is no evidence, and the check is unverified (0035 §3). A cluster read that fails outright is an infrastructure failure, like every other failed read.
- **Only a fault that declares A4 is read back.** No other condition reads injected-fault evidence, so no other fault spends a cluster read on it. db-pool-exhaustion's NetworkChaos isn't read: its condition is A2.

## 3. A write that may have landed is undone

0037 §3 undoes a ConfigMap write that the server stored before its error. The same holds for every write a compensation relies on:
- **A Chaos create** (PodChaos, NetworkChaos, and db-pool's step 1) that errors is followed by a delete of the run's own, named object. Not-found is fine. The original failure is re-raised, and nothing is reported injected.
- **db-pool step 3 (issue #8).** After an orders restart that errors, the pool is restored to "10" and orders is restarted once more, with a value strictly later than the uncertain one, before the NetworkChaos is deleted.
- **The compensating restore.** A restore that errors is read back. If "10" is there, the restart still runs.

## 4. A persisted record that reloads differently leaves the dataset

The writer reads every persisted version-4 record back through declared-version dispatch and validates it again (0034 §9). A record that reloads as anything other than the one validated is moved under `data/runs/rejected/`, never overwriting one kept there, and the writer raises.

## Not resolved here

The attribution check runs on the post-fault snapshot exactly as `capture_settled_snapshot` returns it. That includes one flagged as not settled, whose flag the record keeps in `postfault_settledness`. Whether an unsettled snapshot should instead make attribution unverified changes which runs are discarded. It is left for the owner before M11C, and this decision doesn't change it.

## Verification

Offline only: no cluster, provider or `docker exec` contact. The tests are `tests/test_m11b4a_production_v4.py` and `tests/test_m11b3_chaos_backends.py`, and the new mutants are in `scripts/mutants.toml` (source "0038 …").

## Amendment, 2026-12-03: owner resolution — attribution on an unsettled post-fault snapshot

The owner resolved the item left open under "Not resolved here" above. That section is kept as written: it records that the matter was left for the owner.

**Resolution: the implemented behaviour stands. No code change.** Attribution runs on the post-fault snapshot that `capture_settled_snapshot()` returns, whether `postfault_settledness.settled` is true or false.

`settled=false` alone:
- does not cause `attribution_unverified`;
- does not cause `infrastructure_failure`;
- does not prevent the attribution verifier from running.

**Why.**
- Decision 0015 uses settledness as recorded harm-baseline and evidence state, not as an independent execution gate.
- Decision 0034 §6 lets `postfault_settledness` coexist with an `attribution_unverified` discard. It does not define `settled=false` itself as an attribution failure or an infrastructure discard.
- A new `settled=false -> discard` rule would change which experimental units reach attribution and the alert. That is a methodology amendment, not an implementation interpretation.
- This matters most for faults such as `pod-failure`, whose workload may still be churning at the bounded settle timeout.

**Evidence.** The `postfault_settledness` value stays recorded in the version-4 evidence, and is also retained in the M11C qualification bundle for review.

**Not changed:** production code, tests, mutants, decisions 0033–0037, and the design document.
