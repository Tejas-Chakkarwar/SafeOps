# 0039 — Milestone 11B-4b implementation resolutions

**Status:** Accepted (2026-12-03) for §1–§4. The owner directed these after an adversarial review of the M11B-4b review candidate (`74cd685`), before any M11C live data, cluster rebuild or M11B-4c pass. §5 records readings the code takes where 0033 leaves the reading open; they are recorded here, as CLAUDE.md requires, and stay **open for the owner's explicit confirmation before M11C C1**.

**What it changes:** nothing in the catalog, a target, a variant, a value, a seed, `k`, the common verification and alert contract, the §12 or §13 gates' conditions, the §20.2 items, the §20.3 invalidation table or §21's change control. Decisions 0033–0038 and the design are not edited.

**Design refs:** §5, §11.8, §15 Rules 1, 8 and 12. **Decisions:** 0009, 0012, 0023 §16, 0024, 0033 (§12, §13, §14, §20, §21, §A1, §A3, §A4), 0034 §9, 0035 §3, 0038 §2.

## 1. Missing evidence is never a fault failure

A qualification verdict that couldn't be read is an ENVIRONMENT_STOP (`infrastructure_failure`), never evidence against the fault. That covers a post-run verify that raises, a PVC read that fails after the reset, and a residue check that can't run. What was read is still recorded, and the family stops for review (§21). A reset that doesn't complete stays item 17's failure. A PVC whose identity actually changed stays the fault's failure.

## 2. Evidence is never lost

The harness can only stop a seed in a state its own bundle rules accept. A stop on an emitted alert that has the five canonical fields but that 0034's `AlertV4` refuses is a HARNESS_DEFECT `component_invalid`, and its bundle validates. If the harness ever builds a bundle that its rules refuse, the raw evidence is kept under `data/qualification/m11c/rejected/`. The seed then raises, and the family run stays stopped until reviewed. Every stored finding list is bounded: a count, plus at most 20 examples (CLAUDE.md rule 12). A verdict never depends on how many examples were kept.

## 3. "+ D" is the delay as Chaos Mesh applied it

0033 §13: the same configured delay D through every leg. The object existing doesn't establish that the delay was applied.
- **Leg 1** (§20.4) reads the calibration's NetworkChaos record after the window, through the A4 reader (`network_delay_evidence`; 0038 §2). It passes only when the record shows postgres's pods, and only postgres's, as `Injected`, from a clean start, with at least 297 of 300, and with a reset and clean post-run verify after.
- **Leg 3** reads the seed's own NetworkChaos the same way, after the effectiveness measurement.
- **Not shown applied.** A record that can't be read is an environment stop. In leg 1, a delay that reached other pods is also an environment stop: the leg wasn't measured under its condition. In leg 3 it fails the leg.

## 4. One family run, one surface, one runner

- Item 1 requires the family run's own commit, as well as a recorded commit on a clean tree. A seed or leg 1 on any other commit fails item 1, so a commit made mid-run stops the family instead of mixing surfaces (§A4).
- Family state on an unreadable or dirty tree is never QUALIFIED: no change since the qualification can be ruled out (§20.3).
- One family run at a time holds a lock in the store. A lock left by a process that died is never broken by the harness.
- Leg 1 stops a load whose start response was lost, and never stops someone else's (0009, W5), as seed runs already do.

## 5. Readings recorded for the owner's confirmation (open)

1. **Outcome classes.**
   - ENVIRONMENT_STOP: a pre-run state not shown clean, no steady-state baseline, an unmeasurable verification, failed cluster reads or writes, and a failed global preflight, beside issue #7's three refusals.
   - HARNESS_DEFECT: a working tree that isn't the recorded or family-run commit (item 1), frozen-value drift, and unclassified harness exceptions, beside issues #2 and #9.
   - FAULT_FAILURE: only a requirement that fails on evidence that was read.
2. **When the per-fault evidence is read.** The event-leak inspection, the Pulling checks, pod-failure's eight-tool gate and §12's evidence are read once per seed, right after the alert, while the fault is live. That is the surface an agent would read.
3. **§14's annotation values.** Chaos Mesh's pod-failure annotation (`chaos-mesh-<PodChaos name>-pod-failure-<container>-normal-image`) carries the container's original image as its value. The template already shows that image as authentic state. The gate forbids the Chaos Mesh group and kinds, the PodChaos name, every observed annotation key and `key=value` pair, the fault id, the variant id and the mechanism. It doesn't forbid a value alone (0023 §16: no substring blacklists of authentic evidence).
4. **§12 conditions 3 and 6, from the testbed's own messages.**
   - Each network-latency seed must show gateway `orders unreachable` with `timeout=True`, and no orders `database error` or `database connection pool exhausted`, over a complete read.
   - Each upstream-dependency-failure seed must show one of those orders messages.
   - Presence and absence only: no count and no timing threshold.
   - This reading is stricter than §12's "beyond a possible onset transient". A real onset transient therefore goes to owner review (§12's own collapse path), never an automatic pass.

## Verification

Offline only: no cluster, provider or `docker exec` contact. The tests are in `tests/test_m11b4b_qualification.py` and `tests/test_m11b4b_inspect.py`, in the sections on the adversarial-review fixes. The new mutants are in `scripts/mutants.toml` (source "0039 …").

## Amendment, 2026-12-04: owner resolution of §5

The owner reviewed §5's four readings. §5 above is kept as written: it records that they were open. All four are now **confirmed**, with one narrowing of §5.3, made before any M11C live data.

**§5.1 Outcome classes: confirmed as written.**
- ENVIRONMENT_STOP: a pre-run state not shown clean, no valid steady-state baseline, an unmeasurable verification, or a cluster read or write failure.
- HARNESS_DEFECT `surface_not_clean`: a qualification source tree that isn't the recorded commit on a clean tree.
- FAULT_FAILURE is reserved for a frozen condition that fails after its evidence was obtained and is valid for evaluation. An infrastructure or evidence-read failure is never a FAULT_FAILURE.
- If the current commit, the tree's cleanliness or the needed comparison can't be established, `qualify-status` never reports a family as currently qualified.

**§5.2 Observation point: confirmed.** The per-seed qualification evidence is read exactly once:
- after the alert exists;
- while the injected fault is still live;
- before the representative remediation or the no_action evaluation changes the environment.

That is the deterministic pre-remediation surface the production incident would expose. The same evidence is never collected again, or chosen among, later in the seed.

**§5.3 Annotation values: confirmed, narrowed.**
- **Always forbidden:**
  - Chaos Mesh annotation keys, and their key=value pairs;
  - Chaos object names, Chaos kinds and groups;
  - fault ids, variant ids and mechanism names;
  - any other experiment-specific synthetic marker.
- **A bare value of a `chaos-mesh*` annotation is exempt only when it exactly equals a container image that is authentic workload state for that same pod. Any other bare value stays forbidden.** This is no general exemption for annotation values.
- **Where the authentic image comes from.** Chaos Mesh 2.8.8's pod-failure (`controllers/chaosimpl/podchaos/podfailure/impl.go`, reference pin) does two things in one patch: it writes the original image into the annotation, and it replaces that container's image in the pod's own spec with the pause image. So at §5.2's observation point (the fault live), the pod's own spec no longer carries the original image. Read literally, "the pod's own spec" would forbid the authentic value and fail pod-failure on every seed by construction, against this reading's stated purpose.
- **The owner's further narrowing (2026-12-04).** The images compared against are those in the template of the pod's own controller: its ReplicaSet or StatefulSet, resolved through ownerReferences. 0036 §3's pod-image residue check uses the same source.
  - Exact equality only.
  - No global allowlist, no fault-spec image values, no substring matching, no Chaos-object ground truth, no hard-coded image strings.
  - A pod whose controller can't be resolved has no exempt value (fail closed).
  - The live pod spec's pause image is not exempt by this rule; kubelet's own messages naming it stay allowed as authentic events (0033 §14).
- **Implementation:** `safeops/experiment/qualification/inspect.py` `chaos_annotations`. **Tests:** `tests/test_m11b4b_inspect.py`, section "0039 §5.3". **Mutant:** M11B4B-94.

**§5.4 §12 log markers: confirmed as written.**
- The relevant conditions use presence or absence of the frozen testbed diagnostic markers, with no count threshold and no timing threshold.
- In a network-latency seed, a database-failure marker means the distinctness condition doesn't qualify automatically: the evidence is preserved and the family stops for owner review.
- 0033 allows an onset transient but defines no reproducible rule for one, so none is invented: no "first N seconds", no "first M messages", no "recovered within X seconds".
- A harmless onset transient may therefore stop for owner review instead of being accepted. That conservative false stop is intended.

**Unchanged:** every other §1–§5 resolution, decisions 0033–0038, the design, the catalog, the families, seeds, `k`, the §20.2 checklist, §20.3 invalidation, §21's stop semantics, the db-pool gates and M11C being provider-free.
