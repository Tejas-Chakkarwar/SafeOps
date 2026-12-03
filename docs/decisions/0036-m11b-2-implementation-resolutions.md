# 0036 — Milestone 11B-2 implementation resolutions

**Status:** Accepted (2026-12-03). The owner approved these after an adversarial review of the M11B-2 commit (`1da4d55`), and before any Milestone 11 live data, cluster rebuild or later M11B pass. They are implementation resolutions of decision 0033 (§10, §14–§16, §A3): where 0033 leaves a reading open, this records the one the code takes.

**What it changes:** nothing in the catalog, a target, a variant, a seed, the common verification and alert contract, RBAC, the pause image, `k`, or any version 1–3 record's meaning. 0033, 0034 and 0035 are not edited.

**Design refs:** §5, §11.1, §15 Rules 12 and 15. **Decisions:** 0012, 0013, 0017 §1, 0021, 0022, 0033.

## 1. A chaos listing that can't be established is a failed cluster read

Reset and verify read every Chaos Mesh kind the API serves in the testbed. They require both adopted kinds, NetworkChaos and PodChaos, because their residue can't otherwise be checked. A listing without them, or a malformed line, is never "no chaos" (0033 §16).

`ChaosInspectionError` is a `CommandError`, like every other cluster read that fails outright:
- the CLI maps it to the cluster exit;
- a pre-run reset reports it as not clean, a `pre_run_dirty` discard through the one pre-run path (0017 §1);
- verify counts it as dirty.

It never escapes as an unclassified crash.

## 2. Bad-image eligibility comes from the live cluster's node containers

0033 §A3: eligible means every node `NodeInspector.verify_identity()` proves.

**The candidates are the live cluster's own node containers.** Docker lists every container that kind labels `io.x-k8s.kind.cluster=<cluster_name>`, running or stopped, because a stopped node still holds its image store. The list never comes from the repository's `kind/cluster.yaml`, which can differ from what was actually built.

`NodeInspector` can prove only the control-plane node, so the cluster must consist of exactly `<cluster_name>-control-plane`. Any other node container makes the preflight INSPECTION_UNAVAILABLE. It is never skipped, because its image store would go unread. That holds for the single-node testbed (0033 §A3).

## 3. Readings of 0033 §10, §16 and §A3

- **The pod-image check** (§16, the PodChaos residue proof) compares each testbed pod's container images with the template of its own controller: its ReplicaSet for a Deployment, or its StatefulSet. A pod whose owner can't be resolved is reported, never passed.
  - Verify runs it after the stabilization window. That window already requires every Deployment's pods to be updated and ready, and every StatefulSet's `currentRevision` to equal its `updateRevision`.
  - So at that point a pod's own revision template is its workload's template. Comparing with the pod's own revision avoids judging an old-revision pod mid-rollout. A test pins the StatefulSet wait.
- **imagePullPolicy is projected for every workload container** (§10 rule 5: "each container's"). That includes the postgres StatefulSet's container, so a `Never` left there is caught too. The strategy is projected only for Deployments, which is the field §10 names.
- **Image references are normalized as Docker and containerd do** (§A3, "their full `docker.io/library/…` form"):
  - a reference whose first component isn't a registry (no `.`, no `:`, not `localhost`) is on `docker.io`;
  - a one-component Docker Hub path is under `library/`;
  - an untagged, undigested reference is `:latest`.

  Inventory lines are normalized the same way before an exact comparison, so a short spelling can't hide a cached image.

## 4. The node image inventory is bounded

The inventory is read through a fixed, read-only argv. It is capped at 1,000,000 bytes and 5,000 lines (CLAUDE.md rule 12: every output is bounded). A kind node holds tens of images, so a larger listing isn't one the check can trust, and it fails closed.

## Verification

Offline only: no cluster, provider or `docker exec` contact. The tests are `tests/test_m11b2_residue.py` and `tests/test_m11b2_preflight.py`, and the new mutants are in `scripts/mutants.toml` (source "0036 …").
