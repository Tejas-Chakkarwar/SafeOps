# 0037 — Milestone 11B-3 implementation resolutions

**Status:** Accepted (2026-12-03). The owner approved these after an adversarial review of the M11B-3 commits (`771b03b`, CI fix `2a8c7db`), and before any Milestone 11 live data, cluster rebuild or M11B-4 pass. They are implementation resolutions of decision 0033 (§7, §10, §16, §19.2): where 0033 leaves a reading open, this records the one the code takes.

**What it changes:** nothing in the catalog, a target, a variant, a value, a seed, the common verification and alert contract, RBAC, the shared infrastructure, `k`, or any version 1–3 record's meaning. 0033, 0034, 0035 and 0036 are not edited.

**Design refs:** §5, §9.2, §11.2, §15 Rules 8 and 12. **Decisions:** 0007, 0011, 0013, 0017 §1, 0033, 0034 §3.3, 0035 §1.

## 1. An injection starts only from the desired state

0033 §19.2: "Every injection refuses a no-op before it writes." A value that merely differs from the injected one isn't enough. A leftover from an earlier fault (inventory still at 32Mi when 48Mi is injected) would otherwise be captured as the pre-injection state, and `clear()` would restore the leftover.

- **The Recreate faults** (bad-image-tag, readiness-probe-misconfig, memory-limit-low) start only when the Deployment's canonical projection equals its entry in `config/desired_state.yaml`. That is projection v3, the form `safeops verify` compares, so the API server's defaults never cause a false refusal.
- **service-selector-mismatch** starts only when the selector is the desired one, `{app: payment}`.
- **Unchanged:** the frozen pre-states of replica-count-zero (2), upstream-dependency-failure (1) and db-pool-exhaustion ("10"). bad-deployment-config keeps its decision-0015 behavior.

## 2. `clear()` after a remediation

0033 §16 defines `clear()` as restoring the captured pre-injection state. After the representative remediation, part of that state is already back. 0033 §7.2 notes that rollback leaves the fault-local Recreate in place.

- **A Recreate fault** whose template is still injected, or already repaired, has its captured strategy and template restored in one write (0033 §10 rule 4).
- **A value a remediation already restored** (replicas, selector, env value, or a pool of "10") needs no write. db-pool-exhaustion's `clear()` then only deletes the NetworkChaos: the remediation's composite restart already consumed the value.
- **Anything else** isn't this injection's state. It is refused and left to reset.

## 3. A step-2 write that reached the server is undone

0033 §7.7's compound: if the ConfigMap write fails after the server stored it (a timeout), deleting the NetworkChaos alone would leave `max_pool_size` at "1". Step 2's compensation therefore:
1. reads the ConfigMap back;
2. restores "10" if it holds the injected "1";
3. then deletes the run's NetworkChaos.

The original failure is still re-raised, and the fault is never reported injected.

## 4. Every restart changes the template

The db-pool injection and its `clear()` restart orders with the executor's restart annotation (design §9.2). The value written is always later than the one already on the template, by at least one microsecond, as the executor's own restart guarantees. An equal value would change nothing, so no rollout would start and the configuration would never be consumed.

## 5. Two smaller readings

- **Bool values are refused.** A variant value is never a boolean. `ReplicasVariant(False)` equals `ReplicasVariant(0)` as a dataclass, so containment refuses booleans explicitly, before contact.
- **Version 3 holds one backend.** The version-3 writer refuses a fault that ran two backends, with an explicit error (0034 §3.3). The 0035 §1 symptom guard refuses such a spec first; this is the last line, until M11B-4 writes version 4.

## Verification

Offline only: no cluster, provider or `docker exec` contact. The tests are `tests/test_m11b3_kube_backends.py`, `tests/test_m11b3_chaos_backends.py` and `tests/test_m11b3_catalog.py` (sections "M11B-3 review fixes"). The new mutants are in `scripts/mutants.toml` (source "0037 …").
