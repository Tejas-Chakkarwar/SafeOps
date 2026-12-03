# 0035 — Milestone 11B-1 implementation resolutions

**Status:** Accepted (2026-12-03). The owner approved these after an adversarial review of the M11B-1 commit (`f350d96`), and before any Milestone 11 live data, provider-backed M11 run or later M11B pass. They are implementation resolutions of decisions 0033 and 0034: where those decisions leave a reading open, this records the one the code takes. None changes the catalog, a target, a variant, a seed, the common threshold, window, alert name or expression, the persistence rule, `k`, or any version 1–3 record's meaning. 0033 and 0034 are not edited.

**Design refs:** §6, §11.2, §11.8, §15 Rules 1 and 8. **Decisions:** 0015, 0017 §1, 0030, 0031, 0033 §6.3, §18, §21, 0034 §1, §4.4, §6, §8, §9.

## 1. A run is refused if the record version written can't represent its symptom

**Problem found.** From M11B-1 on, the live fault-spec surface accepts `failed_attempt_rate`, but the production writer still writes version 3 until M11B-4. If a spec declared the M11 metric in between (M11B-3 migrates the catalog before M11B-4 switches the writer), a run would either:
- write a version-3 record carrying M11 semantics whose `held` the frozen historical grammar never checks, which 0034 §1 forbids; or
- fail only at finalization, after the cluster was changed.

**Resolution.** `schema.written_symptom_problem(expression)` states which expressions the version the writer writes (`SCHEMA_VERSION`) can represent:
- version 3: only an expression the frozen historical grammar reads (`http_5xx_rate`);
- version 4: only `failed_attempt_rate > 0.2 over 30s`, byte for byte.

`RunRecordWriter.capture_provenance` applies it first, before the provenance probes and before any cluster contact. A spec it refuses raises `FaultSpecError`: nothing is attempted and no record is written (0017 §1, R1). The rule is keyed on `SCHEMA_VERSION`, so it follows the writer when M11B-4 switches to version 4; nothing else has to change, and from then a historical-metric spec is refused instead. A spec too malformed to show its symptoms is left to the fault-spec loader, unchanged.

## 2. A2 requires at least one changed resource owned by the target

0033 §6.3 names A2 "target-owned state changed" and states its parts:
- the canonical diff is non-empty;
- every changed manageable resource is owned by the target;
- the target's own Service still has a ready endpoint.

Read literally, a diff made up only of non-manageable resources (postgres's StatefulSet, Service or PVC) satisfies the first two parts without any target-owned change.

**Resolution.** A2 also requires at least one changed resource owned by the target. This is the condition's own name, and it is stricter, never looser. Both faults that declare A2 still verify on their expected states (§6.4):
- bad-deployment-config: `Deployment/orders`;
- db-pool-exhaustion: `ConfigMap/db-pool-config`, owned by orders.

With it, no frozen scenario satisfies two conditions; in particular, upstream-dependency-failure's state no longer satisfies A2.

## 3. The attribution verifier's other readings, and fail-closed behavior

- **A3 and A4: "the target depends_on postgres"** means exactly one stateful service among the target's direct `depends_on`. None or several can't establish the claim, so the run is unverified.
- **A4: "the injected NetworkChaos as applied to the postgres pod"** means the evaluator's injected-fault evidence names exactly that dependency's service as the owner of the delayed pods: all of them, and only them.
- **Fail-closed.** Evidence that is missing or malformed is `attribution_unverified`, never a pass and never a crash. That covers a missing snapshot, a projection-version mismatch, a Service or endpoint count that is missing or isn't a non-negative integer, a changed resource outside the ownership map, a resource key that isn't `(kind, name)`, and a topology without its expected shape. A crash would turn the run into an `infrastructure_failure` instead of the discard 0034 §6 defines.
- **The verifier never chooses a target.** It checks P and the one declared condition, and returns VERIFIED or `attribution_unverified`.

## 4. Every harness observation carries a consistent `succeeded`

`SymptomObservation.succeeded` is required, for every metric. Construction refuses an observation with:
- a non-integer count;
- no attempts;
- `succeeded` outside `0..attempts`;
- 5xx outside `0..failed`.

So no producer can hand on a failed-attempt window without the count its value is derived from, or with counts no window can have. This check found an existing offline test fake that scripted 300 5xx into a 100-attempt window (a value of 3.0); the fake now scripts exactly the window's attempts.

## 5. The pilot manifest refuses a record it can't compare

`analysis.manifest.surface_of` reads every `SURFACE_FIELDS` name from the record's provenance model. A model without one is refused (`ManifestError`), never read as null. Version 4 replaces `fault_backend` with `fault_backends`, and a silent null would drop the backends from batch agreement. Version-3 surfaces, and so the M10 manifest, are unchanged. The manifest already admits only version-3 pilot records (0031). How a version-4 surface is compared belongs to the milestone that first compares one (M11D's smoke is excluded from the manifest; 0033 §A1).

## 6. Two further readings, recorded

- **More than five variants.** `qualification_seeds(n)` refuses n > 5 (`FaultSpecError`): five seeds can't cover them, and 0033 §18 and §21 give no rule that drops a variant. Every catalog fault has n ≤ 4.
- **`held` in a version-4 observation** must agree with `> 0.2` for the stored `value` (0034 §4.4 rule 3) and for the rate recomputed from the counts. The two can't disagree in a record the producer writes; the second check only closes the 1e-12 value tolerance.

## Verification

Offline only: no provider request, no cluster contact, no injection. The tests are in `tests/test_m11b1_review_fixes.py` and `tests/test_m11b1_attribution.py`, and the new mutants are in `scripts/mutants.toml` (source "0035 …").
