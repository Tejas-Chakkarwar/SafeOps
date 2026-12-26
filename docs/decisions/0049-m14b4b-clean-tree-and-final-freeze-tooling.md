# 0049 — M14B-4b: one clean-tree semantics (issue #11) and the final-freeze tooling

**Status:** Recorded for M14B-4b (2026-12-26). This decision records M14B-4b's own implementation
resolutions only. It does not amend Decision 0047, which stays authoritative for the campaign
methodology, and it adds no scientific rule. Before any final freeze, any live observation, any
qualification and any campaign unit: none has occurred. No authoritative `freeze.json`, image lock or
capacity proof exists, and M14B-4b created none.

## 1. The owner's instruction (word for word)

Issue #11's fix touches readers that earlier pieces protected. The owner authorized it with this
instruction, quoted from the M14B-4b task prompt:

> Owner instruction: B4b may change only the clean-tree/provenance Git reading in the authoritative readers issue #11 names (including `safeops/experiment/records.py`, `execution/checkout.py`, the qualification path, campaign-open and Phase-A admission), and only as far as needed to make them detect untracked files independently of user Git configuration with one shared semantics. This instruction does not authorize any other change to those files or to the runner, and does not amend Decision 0047.

## 2. Issue #11: one clean-tree semantics

### 2.1 The authoritative readers

Every authoritative clean-tree or provenance reader in `safeops/`, at `03cc0f3`:

| Reader | Where | Feeds |
|---|---|---|
| `ProvenanceSource.collect` | `safeops/experiment/records.py` | every run record's `safeops_tree_dirty` (V4 writer; the campaign, qualification and do-nothing runners use it) |
| `source_state` | `safeops/experiment/qualification/harness.py` | the M11C qualification bundles' `tree_clean`, and the M11D smoke surface (`smoke/coordinator.py` reads `harness.source`) |
| `observe_checkout` | `safeops/experiment/campaign/execution/checkout.py` | campaign opening, the qualification family surface and every Phase-A, do-nothing and qualification admission's `source` (production's `CheckoutFeed`) |

All three ran `git status --porcelain`, which honours `status.showUntrackedFiles=no`, a user-level
excludes file, and a configured `core.fsmonitor` hook (which git executes). Issue #11 names all of
them. No other module in `safeops/` reads the clean-tree state; the freeze, admission and replay
consume these readers' outputs. None of the three is a Gate-v1 dependency (0047 §5: `enums.py`,
`domain.py`, `features/`, `gate/` and the four Gate-v1 configuration files), and no Gate-v1 module
imports any of them.

### 2.2 The semantics

One module, `safeops/experiment/source_tree.py`, holds the argv and its reading; each reader runs it
through its own existing process seam and timeout:

```text
git -c core.fsmonitor=false -c core.untrackedCache=false -c core.excludesFile=<os.devnull>
    status --porcelain --untracked-files=all
```

- **Dirty:** any output line: a staged change, an unstaged change to a tracked file, or an untracked
  file. A git failure, a timeout or no result is dirty (fail closed, as before).
- **Ignored files (existing policy, unchanged):** a path the repository's own `.gitignore` files
  ignore, or `$GIT_DIR/info/exclude` (repository-local state, not Git configuration), is not dirty.
  `data/runs/`, `data/campaign/`, `data/qualification/` and `.safeops/` are ignored by design
  (0006, 0019, 0047 A10).
- **User configuration neutralized**, by command-line options, which outrank every configuration
  scope (system, global, local, worktree, `GIT_CONFIG_COUNT` and `GIT_CONFIG_PARAMETERS`):
  `--untracked-files=all` (so `status.showUntrackedFiles=no` hides nothing), `core.fsmonitor=false`
  (no hook is executed), `core.untrackedCache=false`, and `core.excludesFile=<os.devnull>` (a user
  excludes file, including the default `$XDG_CONFIG_HOME/git/ignore`, hides nothing).

### 2.3 What changed

Only the status argv and its reading in the three readers (plus the two docstring lines in
`checkout.py` that named the old probe), and the new shared module. `records.py` imports the
module inside `collect`, beside the snapshot constant it already imports there, so the import
closure of `safeops.experiment.replay` is unchanged. Before the change the real checkout at `03cc0f3` reported no
untracked file under either semantics (`git ls-files --others --exclude-standard`, with and without
the user excludes file: 0 paths), so a clean real checkout stays clean.

### 2.4 Carried, not changed (whole-project review)

Only untracked-file detection and the fsmonitor hook are neutralized, as the instruction limits it.
Configuration that affects the comparison of tracked files (`core.fileMode`, `core.autocrlf`, clean
filters, submodule ignore settings) and repository selection through the environment (`GIT_DIR`,
`GIT_WORK_TREE`, `GIT_INDEX_FILE`) are unchanged and carried to the whole-project review. Test-only
and repository tooling (`scripts/`, the scope tests' own `git ls-files`) is not an authoritative
reader and is unchanged.

### 2.5 Classification and requalification

The change touches the record writer's provenance reading (`records.py`) and the qualification
harness. Under the frozen 0033 §20.3 classifier, run on the actual files, `records.py`,
`qualification/harness.py`, `campaign/execution/checkout.py`, the new `source_tree.py` and the new
`campaign/execution/final_freeze.py` each invalidate every family, C1–C4; the decision and the tests
invalidate none. C1–C4 requalification before the next qualification attempt was already required (0048 §8);
this adds no new requalification. Issue #11 stays open: its closure is the owner's, after merge.

## 3. The final-freeze tooling (A19.8)

A19.8 assigns the commands that write the image lock, `freeze.json` and the capacity proof to M14B-4,
tested offline only and first run at the final-freeze stage (§19). A19.9 keeps them off the
`safeops campaign` surface, so they are one module entry point,
`python -m safeops.experiment.campaign.execution.final_freeze`, with subcommands `image-lock`,
`capacity-proof`, `freeze` and `check`. Each writer builds its output with the existing B2 machinery,
writes it once (`O_EXCL`, no symlink, fsynced with its directory), never replaces a file, and reads it
back through the existing reader before reporting success. No reader and no admission check changed.
Exit codes follow the campaign command family: 0, 2 usage, 12 refused (nothing written), 14 (`check`
only) an artifact is outstanding, 16 integrity (an existing artifact or the observation is unreadable,
malformed or inconsistent; nothing written). No STOP is recorded by the tooling.

## 4. `image-lock` (0022 §3, §16)

- **Source.** 0022 §3 names the per-bootstrap observation: `.safeops/images.json`, which `cluster-up`
  writes ("what this bootstrap built, loaded and saw running"). Its `running` section records every
  image running in the SafeOps bootstrap namespaces, by the digest the pods report.
- **Contents.** The lock is `{normalized reference: digest}` of every running image, in the canonical
  form `parse_image_lock` reads, `schema_version` 1. Injected references are never running at
  bootstrap (the bad-image reference is absent from the node by construction, 0033 §A3), so none
  enters the lock.
- **Fail closed:** no observation; a symlinked or unreadable observation; invalid JSON, a repeated
  key or a non-standard constant; no running or no built images; a running reference with no digest,
  an unreadable image id, another repository's digest or more than one digest; a digest-pinned
  running reference (a lock key is a tagged reference); two references that normalize to one key; a
  built testbed image not running at its built index digest; an existing lock.
- **Not claimed.** The lock is a `config/` change: the operator commits it, and the classifier runs on
  it (§16, §19). The tool proves nothing about A7: the equivalence of the node's runtime image identity
  with the lock's digest identity remains the live preflight's proof obligation (A7, A7-N1). No lock
  digest was derived offline or populated.

## 5. `capacity-proof` (A18.1, A9, A19.7)

- Writes `data/campaign/m14/provider-capacity.json` once, through `render_capacity_proof`: the frozen
  provider's non-secret identity name, the proven capacity the owner established (a plain decimal of
  at least $60.00) and `established_at`, the recording moment from the tool's UTC clock.
- No provider, billing or Admin API call is made, here or at any admission (A18.1). No key material
  is read, stored or echoed; a secret-shaped identity is refused without echoing it.
- **Fail closed:** a malformed or insufficient amount; a malformed or secret-shaped identity; a naive
  clock; an existing proof; a retained freeze that is invalid (16) or names another identity (12).
- At admission the existing checks are unchanged: a missing, duplicate, conflicting, invalid,
  insufficient, future-dated or other-identity proof is condition 5, `admission_or_budget` (A18.1,
  A18.3).

## 6. `freeze` (§9, §15.2, A18.2)

- **Mechanical preconditions (refused, nothing written):** HEAD readable and the tree clean under §2's
  semantics (through `observe_checkout`), checked again after the freeze is built; the design
  document at HEAD is not the Revision-5.1 blob `63dfe5ea93e943aa87e13f5444c5f9c637f3e812` that 0047
  §15.1 records (§15.2: Revision 6 precedes the freeze); every `REQUIRED_SURFACE_PATHS` file present
  and byte-identical in the working tree and in the commit (the committed image lock included); the
  committed lock valid (else 16); the Chaos Mesh version in the live reader's form `X.Y.Z` with no `v`
  (OD-1-M option (a), 0048 §7); the provider identity valid, non-secret and equal to a retained
  capacity proof's, if one exists; no existing `freeze.json` and no campaign manifest.
- **Output:** `build_freeze` over exactly those inputs, so the model, Gate version, schedule hashes
  (Phase A `ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc`), budgets and
  `tree_clean` are the frozen methodology's own values; the tool prints the SHA-256 that
  `campaign open` anchors as `campaign_opened.freeze_sha256` (A18.2).
- **Operator preconditions, not machine gates:** the whole-project review; the owner's approval of the
  exact Revision-6 text and its `[allow-design-change]` commit; exact-SHA CI; HIST-3's complete A8
  bootstrap down/up; the credential refresh; the classifier on the final surface; C1–C4
  requalification; the capacity preflight before the first qualification call (§19, A8, A9). The
  blob check is necessary, not sufficient: it proves the design changed, not that the change is the
  approved Revision 6.

## 7. OD-1 option (b): not implemented

The owner's ruling OD-1-M (0048 §1): "option (a), host-side NodeInspector observation of the running
Chaos Mesh images, failing closed on any ambiguity; option (b) is left to B4b." It does not require
option (b) before the campaign, and the M14B-4a handover carries option (b) only "if the owner selects
OD-1-M (b)". M14B-4b therefore does not implement option (b) (a retained bootstrap observation that
admission compares with option (a)'s live reading). Option (a) stays the admission's live reading,
unchanged. The owner's ruling, word for word:

> Owner ruling OD-1-B4b: OD-1-M option (b) is not adopted. Option (a), host-side NodeInspector observation failing closed, with the first live observation checked by hand against actual host `ctr` output, is the sole Chaos Mesh platform reading for M14. This does not amend Decision 0047.

## 8. Carried

HIST-3 (the complete approved A8 bootstrap down/up is the first live operation); the OD-1 live
observation and its hand-check against real `ctr` output (NB-1); C1–C4 requalification; WQL-N1;
A7/A7-N1; CR-N1; CF-DOC1; the `safeops campaign run --help` do-nothing text; the compilation of all
M14B owner rulings; WQL-N1's procedure; the whole-project review and Revision 6 before the final
freeze; issue #11's owner-controlled closure; every "changed only since commit X" scope pin a later
change affects must be updated and verified in a full clone.

## 9. Verification

Recorded with the implementation evidence (outside the repository): the issue #11 regression tests
against real throwaway repositories, the tooling tests through the unchanged admission evaluator, the
targeted mutants, and the full offline suite on a locally committed clone.
