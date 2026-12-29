# 0051 — The M14 pre-freeze repair pass

**Status:** Recorded (2026-12-27), M14B, inside the one repair commit (owner answer OQ-15). **It does not amend Decision
0047**, which stays authoritative for the campaign methodology. **Gate v1 stays byte-identical to
`90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`, with no exception**, and a test proves it by blob identity on every run
(§3.1). Before any final freeze, live observation, qualification and campaign unit: none has occurred.

**Starting surface:** `9cc37b4ce5f42e80f8398419409762db16625bba` (Decision 0050), clean, equal to `origin/main`.

**State of this record.** Both sub-passes are implemented. Sub-pass 1 delivered items 1 to 5 and 7, N-9 and this
decision. Sub-pass 2 delivered item 6, the freeze-time Git preflight tool (`scripts/freeze_git_preflight.py` and its
tests), with its implementation resolutions in §3.7. The full-range independent review then accepted the candidate, with
0 blocking findings and 0 owner decisions. Its non-blocking findings F-1, F-3 and F-4 are fixed inside this candidate
(owner answer OQ-17 (c)): F-1 is this paragraph, F-3 is §3.1's account of the first six commits since 3a890ec, and F-4
adds one test for the preflight tool's unprintable-pattern guard, with mutant `M14R-85` beyond §4's table. F-2 concerns a
path outside the repair and is not part of it. The repair lands as one commit.

## 0. How to read the quotations

Quotations follow Decision 0050 §0 exactly: each is a mechanical copy of its recorded source, each source line becomes one
quoted line prefixed `> `, and each names its source file and that file's SHA-256. Paths beginning `~/SafeOps-backups/`
are the owner's preserved prompt files and session evidence outside the repository. The normalizations used here are
0050 §0's **between the markers** (§1) and **whole file** (§2).

## 1. The owner's answers to the repair plan, word for word

Source: `~/SafeOps-backups/m14-repair-implementation-prompt/M14-REPAIR-IMPLEMENTATION-PROMPT.md`, SHA-256
`e3f993f070ee771213955860998d8207c5c1025b93ee15e9d8f6c5a8dffef286` (11524 bytes), **between the markers**. The recorded
copy `~/SafeOps-backups/m14-repair-implementation/s00/owner-answers-repair.md` (4407 bytes, SHA-256
`cd01c2e43c459b7feceb5c490ffeaa470d0e713276470641ff71568cca825a50`) is the same text. The plan the answers refer to is
`~/SafeOps-backups/m14-repair-plan/` (17-entry checksum manifest `99-sha256.txt`).

> Owner answers to the M14 repair plan (2026-12-27). Source: ~/SafeOps-backups/m14-repair-plan/ (10-item-plan.md, 20-exact-file-list.md, 30-owner-questions.md, 40-sequencing.md). None of these answers amends Decision 0047. Gate v1 stays byte-identical to 90c6e9d with no exception.
> OQ-1 (RP-1): Approved: cause removal only. No override, acknowledgement, skip or resume option. After a STOP the owner inspects their own configuration privately, removes the cause, reruns the whole tool until it prints overall PASS, and records a decision containing no key names or values.
> OQ-2: The non-local core.* table is approved as drafted. Explicit local exception: core.ignorecase and core.precomposeunicode in the local configuration, as macOS git init sets them, must not stop the tool; tests must prove it.
> OQ-3 to OQ-8: Approved as drafted, subject to the tests and safe-output requirements in the plan.
> OQ-10 (WQL-N1): Approved: the staged, fsynced write and os.link to the final name, never replacing an existing file, and a torn cleared record as a persistent fail-closed refusal (WORKER_QUARANTINED, exit 14) with no B1 change. Crash-injection tests must cover every crash point of the new write.
> OQ-11 (N-9): Fix N-9 in this pass, through sub-pass 0: a read-only design check that names the exact files, changes and the authority needed for each, then stops before touching any code. Implementation of N-9 starts only after the owner approves that exact file list in writing; any protected file in it needs that explicit approval.
> OQ-12: No change in this pass for the private-runner-helper coupling or the V4-rule drift; the full-range review re-checks them.
> OQ-13, OQ-14, OQ-21: Approved as recommended (isolate final_freeze._git_bytes through the same reader options; clear exactly the seven variables OD-2 lists plus --no-optional-locks and core.attributesFile; the reader-form version grammar).
> OQ-15: Approved: docs/decisions/0051-m14-prefreeze-repair.md is added inside the repair commit and records these answers word for word, the implementation resolutions, and the N-9 decision (approved or declined); if approved, it includes the exact approved file list and the authority for each file.
> OQ-16: Include the truncated comment fix in tests/test_m11b4b_invalidation.py; omit first-review 30 §7 item 5.
> OQ-17: Approved with this precise post-campaign rule. (a) The three later commits come in the order Revision 6, then the CLAUDE.md update, then the image-lock commit, one of each. (b) The Revision 6 commit changes only docs/safeops-design.md and carries [allow-design-change]; the CLAUDE.md commit changes only CLAUDE.md; the image-lock commit only creates config/campaign-images.json, and the rolling test validates that file's content with the existing campaign image-lock grammar and validator. The owner approves the exact Revision 6 and CLAUDE.md text before each commit. (c) Review repairs all land in the one repair commit. (d) In CI (GITHUB_ACTIONS=true) a missing baseline object fails rather than skips. (e) Every commit after the image-lock commit fails the rolling test. Campaign closure cannot be proved from repository contents, because the campaign manifest is gitignored, so no automatic post-campaign transition is built in this pass. The only way past the rolling test after the image-lock commit is a separately reviewed, owner-approved M14 closure change made after the campaign is closed through B1's rules, which defines its own rebaseline. Tests in this pass must prove that any commit after the image-lock commit fails, whatever it contains.
> OQ-18: The three readings are confirmed.
> OQ-19: Ordered sub-passes 0 (N-9 design check; stop for owner approval), 1 (items 1 to 5 and 7, starting with the MF-3 pins) and 2 (item 6, the preflight tool). One uncommitted candidate, one full-range independent review, one closure.
> OQ-20 (OD-12 final approval): The corrected file list is approved: the 30 paths in 20-exact-file-list.md are 4 added and 26 modified (the plan's "3 added, 27 modified" is a counting error); with OQ-15 and OQ-16 the list is 32 paths, 5 added and 27 modified; plus the N-9 files only after the owner approves them under OQ-11. safeops/cli.py is explicitly re-authorized for the campaign run --help text (it was named in the first review's OD-12 list). Any other path discovered during implementation stops the work for owner approval before it is touched.

## 2. N-9: approved

N-9 is the image-lock defect the repair plan assessed (`m14-repair-plan/10-item-plan.md`, "Assessed, not planned"). Under
OQ-11 a read-only design check came first
(`~/SafeOps-backups/m14-repair-implementation/s01/n9-design.md`, amended for the owner's added R-B condition before any
implementation). The owner approved it in writing in the implementing session.

Source: `~/SafeOps-backups/m14-repair-implementation/s00/owner-n9-approval.md`, SHA-256
`7a700ba1f0d6fb3d52212ad5e126bac2b8cb0d4e4fe7456c4591780bfe9af144` (2132 bytes), **whole file** (the recorded copy ends
in one newline the message did not carry).

> Owner approval of N-9 (2026-12-27). This does not amend Decision 0047. I approve N-9 for this repair pass as designed in ~/SafeOps-backups/m14-repair-implementation/s01/n9-design.md, with readings R-A and R-B exactly as that file defines them, plus the one added condition in R-B below. R-A: a built image is accepted only when every imageID digest equals the digest bootstrap computed for it, and its imageID repository is its own or exactly the kind-load import-YYYY-MM-DD form. R-B: a running key that is a bare image id (sha256:<64 hex>) is accepted only when all of that same container status's imageID entries normalize to one identical repository@digest pair (a single digest with conflicting repositories refuses), and exactly one digest-pinned image configured in config/cluster.yaml has that repository and that digest; zero or several matches, a missing or unreadable pin, or a pin that is not digest-pinned refuse the whole lock. The bare id is the image's local config id and is not required to equal the imageID's manifest digest. Tests must cover the recorded M11D observation shape, a wrong digest, zero matches, multiple matching pins, multiple imageID digests, one digest with conflicting repositories, and every existing refusal for chart images. Approved files: safeops/experiment/campaign/execution/final_freeze.py (protected; N-9 logic), safeops/experiment/campaign/execution/production.py (protected; the admission fallback for the configured pinned image only), tests/test_m14b3b2b1_wiring.py (new path, tests only), plus N-9 content in the already-approved tests/test_m14b4b_final_freeze.py, scripts/mutants.toml, tests/test_m14_repair_scope.py and docs/decisions/0051-m14-prefreeze-repair.md: 33 paths, 5 added and 28 modified. Residual risk accepted: the node's listing shape for the digest-pinned image is inferred, not observed; if the live listing differs, image-lock or admission refuses and a reviewed repair follows, and nothing is ever loosened at the console. Record this approval word for word, amend n9-design.md for the added R-B condition before implementing, and quote this approval in 0051.

### 2.1 What N-9 is

The retained M11D smoke record (`data/qualification/m11d/v4-smoke/attempts/147dfab6-…/record/240c7265-….json`, SHA-256
`c84c5d362cf3faca144085bdcdbad9065442c4f8601fcecfb45cee36d3d012bd`) copies the bootstrap observation's `running` section.
Under the image-lock writer as it stood at `9cc37b4`, three of its seven entries refuse:

- the two built images, `safeops-loadgen` and `safeops-testbed`, run with image id repository
  `docker.io/library/import-2026-12-05`, the name `kind load image-archive`'s containerd import gives them. Bootstrap
  accepts that, since it checks only the digest. The lock writer also required the repository to equal the key's own, so
  it refused them. The observation is sorted, so loadgen would have been the first refusal at the live image-lock step;
- postgres, pinned by tag and digest (`config/cluster.yaml` `postgres_image`), is reported by its pod as a bare image id
  `sha256:<config id>`. The lock writer normalized that to `docker.io/library/sha256:…` and refused it.

On the admission side, containerd keeps no tag row for an image pulled by tag and digest. A tagged postgres lock key would
therefore be `image_evidence_missing` at every admission. That listing shape is inferred, not observed; the owner accepted
this residual risk in the approval above.

### 2.2 The exact approved file list and the authority for each

| Path | A/M | N-9 change | Authority |
|---|---|---|---|
| `safeops/experiment/campaign/execution/final_freeze.py` | M | readings R-A and R-B in `lock_from_observation`; `configured_pins`; `write_image_lock` passes the pins | protected; the owner's N-9 approval (§2), naming it for N-9 logic; also item 1 (OQ-20) |
| `safeops/experiment/campaign/execution/production.py` | M | `digest_ref`, `digest_pinned_locks`, the `pick_locked_images` fallback for the configured pinned image only, `LiveReaders.images` passing the bound configuration's pin | protected; the owner's N-9 approval (the admission fallback for the configured pinned image only); item 5's docstring (OQ-20) |
| `tests/test_m14b3b2b1_wiring.py` | M | tests W1 to W5 and the pin-refusal tests (additions only) | the owner's N-9 approval (new path, tests only) |
| `tests/test_m14b4b_final_freeze.py` | M | the M11D-shape, refusal and end-to-end tests | already approved (OQ-20); N-9 content by the N-9 approval |
| `scripts/mutants.toml` | M | M14R-36 to M14R-51 | as above |
| `tests/test_m14_repair_scope.py` | A | the N-9 path in `REPAIR_PATHS_LANDED`; production's and final_freeze's component pins | as above |
| `docs/decisions/0051-m14-prefreeze-repair.md` | A | this section | as above (OQ-15) |

The repair is therefore 33 paths: 5 added and 28 modified. No B1 file (`state.py`, `manifest.py`, `schedule.py`,
`population.py`) and no B2 file (`freeze.py`, `admission.py`, `evidence.py`) changes. `freeze.check_image_map` still
refuses `@` in a lock key. `config/`, `bootstrap.py`, `safeops/cluster.py` (imported only) and
`safeops/environment/node.py` are unchanged.

### 2.3 The readings as implemented

- **R-A (built images).** A running key whose normalized form is a built image's: each image id must name the key's own
  repository or exactly `docker.io/library/import-YYYY-MM-DD` (month 01 to 12, day 01 to 31). Each image id's digest must
  equal the digest bootstrap computed for that image, and the existing check that every built image runs at its index
  digest stays. Every other key keeps the original repository check, so the chart images' refusals are unchanged.
- **R-B (the digest-pinned database).** A running key that is a bare image id `sha256:<64 lowercase hex>`:
  - every image id of that same key must normalize to one identical `repository@digest`; several digests, or one digest
    under conflicting repositories, refuse;
  - exactly one configured digest-pinned image must have that repository (tag removed) and that digest; zero or several
    refuse;
  - the lock entry is that pin's tagged key at that digest, for example `docker.io/library/postgres:16-alpine`;
  - the bare id is the image's local config id and is not compared with the digest.
- **The pin source.** `config/cluster.yaml`'s `postgres_image`, named explicitly and read through the existing
  `safeops.cluster.load_cluster_config`. A missing or unreadable file, a missing key, or a pin without both a tag and a
  `sha256:<64 hex>` digest refuses the whole lock (`INTEGRITY` 16, nothing written), even when no bare-id entry needs
  it. `production.digest_pinned_locks` is the one parser, used by both the lock writer and admission.
- **Admission.** In `pick_locked_images`, a frozen reference present as a tag row is taken exactly as before, and a tag
  row wins over everything. Only a frozen reference that is a configured pin and has no tag row is read from
  containerd's tag-removed `registry/path@<pinned digest>` row. Any other absent reference stays absent, which admission
  reports as `image_evidence_missing`. `LiveReaders.images` derives the pin from the run's bound configuration before
  any node contact; an unusable pin is a `LiveReadError`.
- **A7 is unchanged.** The equivalence of the node's runtime image identity to the lock's digest identity remains the
  live preflight's proof obligation. If the live listing differs from the inferred shape, image-lock or admission
  refuses and a reviewed repair follows. Nothing is loosened at the console.

## 3. The repair, item by item, with the implementation resolutions

### 3.1 Item 2: MF-3, CI and OD-5

- **Closed-interval pins.** Every history assertion in the nine pin files compares two fixed commits, never the
  working tree:
  - d2cc337..cb5c4cf (B3b-2a);
  - cb5c4cf..7de0638 (B3b-2b-1);
  - 7de0638..bf3bf45 (B3b-2b-2);
  - bf3bf45..5f03a9a (B4a-1's QR-RV1 component pin, OQ-18);
  - 5f03a9a..c1d678c (B4a-2);
  - c1d678c..03cc0f3 (PERF-N1);
  - 03cc0f3..ffe2b7f (B4b).

  `tests/m14b4b_pin.py` holds the shared readers (`history_names`, `history_text`, `require_commit`). Its `check` and
  `tests/perfn1_pin.py`'s `check` compare `git show` texts at both ends. The per-file Decision 0048, 0049 and 0050
  special cases are gone, because each interval's own expectation is exactly what it changed. A new closed pin covers
  Decision 0050's commit (ffe2b7f..9cc37b4: 0050 plus the six scope tests). No first-parent merge exists since 3a890ec.
- **The first six commits since 3a890ec have no per-commit pin.** `git rev-list --reverse 3a890ec..d2cc337` lists exactly
  six commits, each the parent of the next:
  - `42a4256fda247134cb90fe59a8bef5c8c2134c7e` (feat: implement M14 campaign evidence core; parent 3a890ec);
  - `744ab727b47d3de2d781bd6858bda0547087ac28` (docs: resolve M14B-2 owner clarifications);
  - `f2d9d19094ac4ba398b8ee5db983fa3a93d843dd` (feat: implement M14 freeze and admission control plane);
  - `ca513abc04a7d1dbdcfb69e4dacdd8de291d1287` (docs: resolve M14B-3 owner questions);
  - `05bd06ee5f9f36c30c75b088aa6f79b919c9f702` (feat: implement M14B-3a qualification evidence path);
  - `d2cc33753776b5ca2f2500dfbc105554e80379b9` (feat: implement M14B-3b-1 rebuild authority and campaign opening).

  No test pins what any of these six changed against its parent; d2cc337 appears only as the start of the first closed
  pin above. This does not weaken the protection. A commit's hash covers its parent's hash, so every pinned later commit,
  and 9cc37b4 itself, fixes its whole ancestry: 9cc37b4 names ffe2b7f as its parent, and so on back through d2cc337 and
  the five before it to 3a890ec. The rolling test requires 9cc37b4 to be an ancestor of `HEAD`, so no checkout that
  passes it can hold different content for any of the six. A closed pin of fixed history records what an interval
  changed; it adds no protection that the ancestry does not already give. The plan's "pinned commit by commit" is
  therefore met by the ancestry of 9cc37b4 for these six, and no pin is added for them.
- **Missing history.** A missing history object is skipped locally (a shallow checkout) and fails under GitHub Actions
  (`GITHUB_ACTIONS=true`; OQ-17 (d)).
- **The rolling test** (`tests/test_m14_repair_scope.py`; OQ-17):
  - while the repair is uncommitted, the working-tree change against 9cc37b4 must be exactly the repair paths with their
    A/M statuses. Committed, the first commit after 9cc37b4 must change exactly them;
  - every later commit must be, in order and once each:
    - Revision 6: only `docs/safeops-design.md`, status M, `[allow-design-change]` in the message, and a design blob
      other than Revision 5.1's;
    - the CLAUDE.md update: only `CLAUDE.md`, status M;
    - the image-lock commit: only `config/campaign-images.json`, status A, whose content parses under the existing
      campaign lock grammar (`freeze.parse_image_lock`);
  - one pending working-tree change may match the next template by paths alone; its marker is enforced at push by
    `check_repo_policy.py`;
  - a merge commit is refused;
  - every commit after the image-lock commit fails, whatever it contains, and so does any working-tree change after it
    (OQ-17 (e)). No automatic post-campaign transition exists. The decision logic is a pure function with self-tests,
    and one disposable-repository test exercises the real git plumbing.
- **Split inventory.** During sub-pass 1, `REPAIR_PATHS_LANDED` held the 31 sub-pass-1 paths and `PENDING_ITEM_6` the
  two item-6 paths, which had to be absent until sub-pass 2 merged them; this kept the suite green at the handover.
  Sub-pass 2 merged them: `REPAIR_PATHS_LANDED` now holds all 33 paths, `PENDING_ITEM_6` is empty, and
  `REPAIR_PATHS = REPAIR_PATHS_LANDED`. Each repair path's classifier expectation is pinned, and each touched protected
  production file has a component pin (top-level statements; class members for `LiveReaders` and `ProvenanceSource`).
- **Gate v1 by blob identity.** The 17 modules of the Gate-v1 import closure and the six configuration files carry their
  `90c6e9d` blob ids as data. A test compares every working-tree file's git blob id; this needs no history, so it never
  skips. A self-test proves the comparison detects a change and a deletion, and a companion test re-derives the AST
  import closure and finds exactly the pinned 17.
- **CI.**
  - The test job's checkout has `fetch-depth: 0`.
  - *Resolution:* the plan's extra `pytest` step for the 250-unit file conflicts with an existing pinned rule:
    `tests/test_m14b3b2b1_repair2.py::test_r2_r10_ci_runs_the_offline_tests_only_through_make_test` (R10), which
    forbids any CI `run` containing `pytest` and requires `Offline tests` to be exactly `make test`. So `Offline tests`
    stays `make test` and writes its own JUnit report (`PYTEST_ADDOPTS: --junitxml=${{ runner.temp }}/…`). The next
    step reads that report. It prints each 250-unit test's duration and the file's total, and fails if the file ran
    nothing or skipped or failed anything. The 250-unit file is not run twice.
  - A `pull_request` run checks out a synthetic merge commit, which the rolling test refuses; the project pushes to
    `main`, and CI is read on `push` semantics.

### 3.2 Item 3: the issue #11 readers (OD-2, OD-3, S5-OD1, S5-MF1 to MF3; OQ-14)

- **`source_tree.py`** has:
  - `LOCATION_VARIABLES`: exactly OD-2's seven;
  - `reader_env()`: this process's environment without them;
  - `git_argv(root, …)`: `git --git-dir=<root>/.git --work-tree=<root> --no-optional-locks …`;
  - `STATUS_ARGV`, which gains `-c core.attributesFile=<os.devnull>`. `core.fileMode` is not overridden (OD-3, OD-A).
- **The readers.** `records.ProvenanceSource.collect`, `qualification.harness.source_state` and
  `campaign.execution.checkout.observe_checkout` run both the HEAD read and the status read through
  `git_argv(root, …)` with `env=reader_env()`. `kind version` is unchanged. The import of `source_tree` in `records.py`
  stays lazy, so replay's import closure is unchanged.
- *Resolution:* `reader_env` takes an optional mapping and defaults to `os.environ` internally. The B4b scope pins
  `source_tree.py` to the standard library's `os` only, and forbid the word `environ` in `final_freeze.py`, which uses
  `reader_env()` for OQ-13. So there is no `collections.abc` import, and the annotation is `dict[str, str] | None`.
- **The documented boundary (OD-3).** Repository-local clean filters, `.git/info/attributes` and other deliberate local
  configuration stay outside what the read can neutralize. A test pins that a local filter can still hide a same-size
  modification. The freeze-time preflight (item 6) covers it.
- **Tests.** `tests/test_m14_repair_git_isolation.py` covers the system review's §5.5 items 1 to 8 against all three
  readers through their real process seams, under a synthetic HOME and XDG configuration directory. Each hostile
  setting is first shown to fool plain git.

### 3.3 Item 1: final-freeze tooling (MF-1, N-7, N-8, OQ-13)

- **Reader forms (MF-1).** `KUBERNETES_VERSION` is `v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+_-]+)?` and `KIND_VERSION`
  is `v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?`, both ASCII-only and matched in full. `freeze` refuses any other form
  (12, nothing written). `check` returns 16 for a retained freeze whose platform is not in the live readers' forms.
- **N-7.** `check` with a freeze and no lock returns 16 (14 stays for "nothing yet"). `freeze` refuses (12) once
  `data/qualification/m14/` exists as anything but an empty, real directory.
- **N-8.** Creating the campaign directory walks each component below the repository root. Each is opened with
  `O_DIRECTORY|O_NOFOLLOW` relative to its parent's descriptor, or created with `mkdir(dir_fd=…)` and then opened. A
  symlinked intermediate (`data`, `data/campaign`) is refused, and nothing is created through it.
- **OQ-13.** `_git_bytes` (the freeze's `cat-file` and `rev-parse` reads) uses `git_argv` and `reader_env()`.
- **N-12.** An end-to-end test runs `image-lock` → commit → `capacity-proof` → `freeze` on the M11D-shape observation and
  builds the platform section through the real readers' parsing:
  - `LiveReaders.kubernetes_version` and `kind_version`, over a fake `kubectl version -o json` and `kind version`;
  - `running_chaos_mesh_version`, over fake `ctr` listings.

  The node images go through `parse_ctr_images` and `pick_locked_images` over a containerd digest-pull listing. It then
  drives `evaluate_campaign_admission` with an anchored, open B1 state and a pending reservation, and finds no failure.
  A hand-placed freeze with un-prefixed versions gives exactly `platform_version_mismatch`.
- *Resolution:* the final-freeze test fixture's `config/cluster.yaml` is the repository's real file, since image-lock
  now loads it. This changes fixture data only, no assertion. Two fakes that keyed on argv positions now match the
  isolated argv exactly.

### 3.4 Item 4: WQL-N1 (OD-9; OQ-10)

- **The write.** A ledger record is written complete to `worker-quarantine.staging/<name>.<uuid>.tmp` beside the
  ledger, then fsynced. It is then `os.link`ed to its final name, which never replaces an existing name
  (`FileExistsError` keeps the idempotence check). The ledger directory is fsynced, the staging file unlinked and the
  staging directory fsynced. A crash at any point leaves the final name absent or complete. A leftover staging file is
  never a record and is never deleted automatically.
- **A torn `cleared` record.** A present but unreadable or invalid record is a persistent fail-closed refusal: "a torn
  worker-quarantine record: STOP for the owner's decision (OD-9); no automatic recovery; never edit or delete ledger
  files". Every `campaign run`, Phase A and do-nothing, ends `WORKER_QUARANTINED` (exit 14), and `campaign status`
  shows it. It is not a B1 STOP event, so `state.py` and `manifest.py` are unchanged.
- **Tests.** Crash-injection tests cover every crash point of the new write: after the staging file is created,
  mid-write, before its fsync, before the link, after the link but before the directory fsync, and before the unlink.

### 3.5 Item 5: stale text (NB-1, CF-DOC1, `campaign run --help`)

- `opening.py`'s docstring and `CheckoutObservation` comment name the shared clean-tree read.
- `production.py`'s docstring records OD-1-B4b (option (a) is the sole reading; option (b) is not adopted), states that
  failing closed does not cover a wrong acceptance, and describes N-9's fallback.
- `commands.py` names who takes each campaign lock: for `run`, the do-nothing dispatcher `do_nothing._Dispatch.run`.
- `cli.py`'s `campaign run` help text names the do-nothing block. A test asserts it.

### 3.6 Item 7

The truncated comment in `tests/test_m11b4b_invalidation.py` (the M14B-4b review's N-6) is completed (OQ-16).

### 3.7 Item 6: the freeze-time Git preflight tool (owner ruling 2; 0050 §8; OQ-1 to OQ-8; RP-1 to RP-8)

- **Files.** `scripts/freeze_git_preflight.py` and `tests/test_m14_repair_git_preflight.py`. The tool uses the standard
  library only, imports no `safeops` module, and no `safeops` module imports it (both pinned by AST tests). It also
  parses as Python 3.9, because the operator's `python3` may be the system one.
  - Invocation: `python3 -I scripts/freeze_git_preflight.py --repo <root>`.
  - Exits: 0 PASS, 1 FAIL, 3 STOP, 2 usage. It writes nothing.
- **Order (0050 §8).** Step 1 runs environment, locations, readability, local, scopes, hooks, info and attributes. Step 2
  runs the index flags, then the ignored set.
  - The tool stops at the first check that does not pass, and prints `OVERALL PASS` only when all ten passed.
  - There is no override, acknowledgement, skip or resume option (OQ-1).
- **Every Git command** carries `--no-optional-locks -c core.fsmonitor=false -c core.hooksPath=<devnull>`. Git's standard
  error goes to the null device and is never read; the exit status alone decides.
- *Resolution: FAIL or STOP.* Both end the run and need the owner's review (0050 §8); only the exit status differs.
  - **FAIL** is a definite breach of a stated requirement: an existing configuration file that cannot be read, an
    unresolved include, a forbidden local key, a false or invalid `core.fileMode`, or a flagged index entry.
  - **STOP** covers everything else, including what the tool cannot establish and what 0050 or OQ-8 name as stops: a
    `GIT_` variable, an unknown location, an unparseable file, an unevaluated relevant key, hooks, `info/`, filter
    attributes, the ignored set, a failed Git command, or an unexpected error.
- *Resolution: locations (RP-4; OQ-5).*
  - **System file.** It is the path the installed Git reports for `git config --system --edit` under
    `GIT_EDITOR=printf %s`, with no global or system file read. This works whether the file exists or not.
  - **Built-in directory.** It is `<git --exec-path>/../../share/git-core`.
    - On Apple Git 2.39.5 the session observed, by a sandbox denial and never by reading, that Git reads
      `share/git-core/gitconfig` and `share/git-core/gitattributes` whenever the system scope is on.
    - `GIT_CONFIG_NOSYSTEM` and `GIT_ATTR_NOSYSTEM` skip them.
    - Other builds normally have neither file, which passes.
  - **System attributes file.** It is `gitattributes` beside the system file: Git's build puts both in `sysconfdir`, and
    the Apple binary names `/etc/gitconfig` and `/etc/gitattributes`.
  - A location that cannot be established STOPs.
- *Resolution: reads of one file.* Every `git config --file` read, and the location probe, runs in the root directory
  with `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=<devnull>`.
  - The reason: Git loads the global file and follows its includes at startup, and dies on an unreadable include. That
    would otherwise turn the readability FAIL into a STOP.
  - **Includes.** `--file` follows none, so the tool resolves them itself:
    - `~/` is expanded from HOME, and a relative path is taken from the including file's directory;
    - a `%(prefix)` or `~user` form cannot be resolved, which FAILs;
    - more than 10 levels of nesting STOPs.
- *Resolution: values.* Only the values of `core.filemode`, `core.attributesfile`, `include.path` and
  `includeif.*.path` are read, by `--get-regexp -z` (which tells a key with no value from an empty one), and none is
  printed.
  - The boolean grammar is Git's `git_parse_maybe_bool` and `git_parse_int`.
  - A test checks it against real Git on 33 synthetic values.
- *Resolution: other relevant keys outside the local scope.*
  - `diff.*` has no OQ-2 rule, so it STOPs (0050 §8, "every other relevant key").
  - `include.<other>` and `includeif.<condition>.<other>` STOP.
  - `filter.*` passes, because the attribute check STOPs on any assigned filter.
  - OQ-2's local exception holds by construction: the local check forbids only 0050 §8's keys. A test proves
    `core.ignorecase` and `core.precomposeunicode` pass locally and STOP in `.git/config.worktree`.
- *Resolution: attribute sources.*
  - **Readability.** These must be readable if they exist: the XDG default, every `core.attributesFile` target, the
    system and built-in attribute files, and every `.gitattributes` in the root or in a directory that holds a tracked
    path. Those are the only ones Git consults for tracked paths, and they include untracked and ignored ones. A
    symlinked or non-regular `.gitattributes` STOPs.
  - **Lexical scan.** The system and built-in attribute files are also scanned as text. Any line naming `filter` as set
    or with a value STOPs, macro lines included, whatever path the line matches. The rule is conservative because tests
    cannot make Git read those files: Git has no redirection for the system attributes file.
  - **`check-attr`** runs in worktree mode. `unspecified` and `unset` are the only passing values.
- *Resolution: the ignored set (OQ-3).* `check-ignore -v -n -z --no-index --stdin` gives exactly one record per listed
  entry, so an unattributed entry is counted.
  - Observed on Git 2.39.5: a self-ignoring untracked directory `u/` is listed together with its contents, each decided
    by `u/.gitignore`.
  - None of them is attributed to the root file, so the check STOPs (C-1).
- *Resolution: output.* Each check prints one line with a fixed message, then labelled counts. Each passing
  configuration check also prints its inventory of key counts by scope and namespace.
  - A label is one of: an allowlisted key name, an OQ-4 namespace or `(other)`, an OQ-7 name or `(other GIT_ variable)`,
    an OQ-8 `info/` name, a scope name, a fixed phrase, or a root `.gitignore` line number and pattern (printed only
    when it is printable ASCII).
  - An unexpected exception prints a fixed line and STOPs.
- *Resolution: test seams.* `run(..., git_env=, builtin_dir=)` exists for tests only (a synthetic system file and
  built-in directory). `main()` passes neither, and an AST test pins this.
- **Tests.** Every case uses a disposable repository built from a synthetic template, under a synthetic HOME and XDG,
  with a logging `git` shim. Fake tokens are generated at run time.
  - The module also ran alone in a containment that denies reading the host's system and built-in Git configuration and
    attribute files: 217 passed.
- **Boundary (0050 §8; owner ruling 2).**
  - **Gate v1.** The tool and its tests are outside it: 0047 §1 and §18 bound it to the Gate-v1 import closure, which
    lies under `safeops/` and imports no `scripts/` or `tests/` module. The blob pin (§3.1) re-proves Gate v1 on every
    run.
  - **Requalification.** The frozen classifier maps `scripts/*` and `tests/*` to code M11C never exercised (NONE;
    0047 §9, §18-16, §19). Neither path is in `REQUIRED_SURFACE_PATHS` or `FROZEN_CONFIG_PATHS`.
  - **Still pinned.** Both are inside the pinned campaign commit (0047 §9; admission's `SOURCE_COMMIT_MISMATCH`).
- **Operator notes.**
  - IDE terminals commonly set `GIT_ASKPASS`, `GIT_EDITOR` or `GIT_PAGER`, which STOP; the remedy is a plain terminal
    (RP-7).
  - After a STOP the owner removes the cause privately, reruns the whole tool until `OVERALL PASS`, and records a
    name-free decision (OQ-1).

## 4. Mutants

`scripts/mutants.toml` is append-only. Four entries are **repointed**, keeping the same id, guard and kill tests while
`old`/`new` follow the moved text: M14B3B2A-R2-C2-M17 (quarantine.py's torn-record read), M14B4B-6 (records.py's status
read), M14B4B-21 (final_freeze.py's repository check, now the non-built branch) and M14B4B-22 (the built-image
index-digest check).

The new entries are `M14R-1` to `M14R-85`:

| IDs | Item |
|---|---|
| 1–6 | item 1 |
| 7–12 | item 2 (test code, killed by the self-tests) |
| 13–29 | item 3 |
| 30–33 | item 4 |
| 34–35 | OQ-13 |
| 36–51 | N-9 |
| 52–75 | item 6: the plan's 24 invariants, one each |
| 76–84 | item 6: further safety invariants |
| 85 | full-range review F-4: an unprintable root `.gitignore` pattern is never printed |

The further item-6 invariants (76–84) are:
- an unexpected error's message is never printed;
- a system or built-in attribute file naming `filter` STOPs;
- a tracked path with a line break STOPs;
- an existing unreadable attribute source STOPs;
- `diff.*` outside the local scope STOPs;
- any `core` key outside the OQ-2 table STOPs;
- an included file's keys are evaluated in the including scope;
- every Git command neutralizes fsmonitor;
- the ignored-set read neutralizes `core.excludesFile`.

*Resolution:* two item-6 mutants would be equivalent and are not added.
- Removing `core.worktree` or `core.hookspath` from the always-STOP set: the "everything else in `core`" rule still STOPs
  them.
- Removing `core.hooksPath=<devnull>` from the Git options: no command the tool runs writes the index or otherwise runs a
  hook. Both stay pinned by tests.

*Resolution:* R-A's per-image-id comparison with the built digest is defence in depth. The existing every-built-image
check alone refuses every case it catches, so a mutant of it would be equivalent and is not added. That invariant stays
guarded by M14B4B-22.

## 5. Classifier and boundaries

- **Classifier.** The production paths are ALL:
  - `campaign/*`, `records.py` and `qualification/harness.py` are shared surfaces;
  - `source_tree.py` is unclassified.

  `cli.py`'s actual change is the `campaign_run` component (NONE). Tests, `scripts/`, `.github/` and `docs/` are NONE.
  C1 to C4 are already invalidated (0048 §8; 0049 §2.5), so the pass adds no requalification.
- **Untouched:** Gate v1 (blob-identical to `90c6e9d`), B1, B2, `phase_a.py`, `do_nothing.py`, the runner, `schema.py`,
  `replay.py`, `environment/`, `bootstrap.py`, `config/`, `Makefile`, `pyproject.toml`, `uv.lock`, `CLAUDE.md` and
  `docs/safeops-design.md`.
- **Not changed (OQ-12).** The private-runner-helper coupling and the V4-rule drift; the full-range review re-checks
  them.
- **After the repair commit (OQ-17).** Exactly Revision 6, then the CLAUDE.md update, then the image-lock commit. Moving
  past the rolling test after the image-lock commit needs a separately reviewed, owner-approved M14 closure change made
  after the campaign closes under B1's rules, which defines its own rebaseline.

## Amendment, 2026-12-27: owner ruling CI-FIX-1 (the hosted CI failure on the repair commit)

**Status:** Recorded (2026-12-27) in the one follow-up commit after the repair commit
`4d5a7781929dbe83e2ee31d27ea1e453c590e1d0`. **It does not amend Decision 0047.** The text above this amendment is
unchanged. Gate v1 stays byte-identical to `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`, and
`scripts/freeze_git_preflight.py` and every production file stay byte-identical to `4d5a778`.

### A.1 The ruling, word for word

Source: `~/SafeOps-backups/m14-ci-fix-prompt/M14-CI-FIX-PROMPT.md`, SHA-256
`3f786a9c16460d42b582c2f822b2efd113d7192303392cf6809811c34729bfd9` (7534 bytes), **between the markers** (§0). It is
quoted from its recorded file, `~/SafeOps-backups/m14-ci-fix/s00/owner-ruling-ci-fix-1.md` (1764 bytes, SHA-256
`0415606f766843c3e3ccdf744d24144d5b768de8824ee264bc80183ef9870250`), **whole file**; the file holds exactly the bytes
between the markers, one separating space removed at each end. The ruling is one line.

> Owner ruling CI-FIX-1 (2026-12-27). This does not amend Decision 0047. I authorize one follow-up commit after 4d5a7781929dbe83e2ee31d27ea1e453c590e1d0 to fix the hosted CI failure in run 52123046117. It may change only these paths. (1) tests/test_m14_repair_git_preflight.py: the boolean-grammar comparison test, so that for every value the tool's reading must either equal the installed Git's reading or be invalid; the test must still fail if the tool accepts a value the installed Git rejects or reads a different boolean than Git; and for Git's documented boolean forms (true, yes, on, 1, false, no, off, 0, and the empty value) the tool's reading must equal Git's exactly, never invalid. (2) tests/test_m14_repair_scope.py: re-baseline the rolling test. BASE moves to 4d5a7781929dbe83e2ee31d27ea1e453c590e1d0; the repair-commit path set becomes exactly this follow-up commit's paths; a closed pin fixes 9cc37b4..4d5a778 to exactly the 33 repair paths; the three later templates (Revision 6, the CLAUDE.md update, the image-lock commit, in that order) and the rule that every commit after the image-lock commit fails stay unchanged. (3) scripts/mutants.toml: only if a kill node or match text must follow these test changes, append-only or same-ID repoint, each disclosed. (4) docs/decisions/0051-m14-prefreeze-repair.md: an appended, dated amendment recording this ruling word for word, the cause, the re-baseline, and a correction of the opening paragraph's stale statement that M14R-85 is beyond §4's table; the earlier text stays unchanged. scripts/freeze_git_preflight.py and every production file stay byte-identical. Exact-SHA CI must pass, with the history pins run unskipped and the 250-unit duration printed, before the repair pass counts as closed.

### A.2 The cause

Hosted CI run 52123046117 on `4d5a778` failed one test, `1 failed, 10108 passed, 110 skipped`:
`tests/test_m14_repair_git_preflight.py::test_the_boolean_grammar_matches_real_git[v26]`. The test required the
preflight tool's `parse_bool` reading of each value to equal exactly the installed Git's
`git config --type=bool` reading. For the value `-2147483648`, CI's Git 2.56.1 reads `true`, while the tool and the
local Apple Git 2.39.5 treat it as invalid. Git versions differ at this edge of the integer grammar, so exact equality
does not hold across them. The tool is the stricter one there, and strictness is the safe direction: an invalid
`core.filemode` reading is not `True`, so the tool fails that check (`filemode_problems`). The repair commit's local run
used Apple Git 2.39.5, where the two readings agree, so the difference surfaced only on CI.

### A.3 The test change

`test_the_boolean_grammar_matches_real_git` now applies `boolean_reading_problem` (ruling item 1):
- for every value, the tool's reading must equal the installed Git's reading or be invalid; the test still fails if the
  tool accepts a value the installed Git rejects or reads a different boolean than Git;
- for Git's documented boolean forms (`true`, `yes`, `on`, `1`, `false`, `no`, `off`, `0` and the empty value, the words
  compared case-insensitively), the tool's reading must equal Git's exactly, never invalid, so an always-invalid parser
  fails the test.

Every earlier case is kept, with its id (`v0` to `v32`). Three cases are appended, `yes`, `on` and `off` (`v33` to
`v35`), so each documented form is checked against real Git in its own spelling; a companion test pins that every
listed form is a case. The rule itself has hand-written self-tests (`BOOLEAN_RULE_CASES`) showing it refuses a tool less
cautious than Git: accepting a rejected value, reading the other boolean, or reading a documented form as invalid. A
further test pins that an always-invalid parser fails every documented form.

No Git 2.56 was run for this change. The one observed difference is `-2147483648` (Apple Git 2.39.5 rejects it; CI's Git
2.56.1 reads `true`), and the new rule accepts both readings of it because the tool's reading is invalid. CI run
52123046117 passed the other 32 earlier cases under exact equality, so for each of them the tool's reading equalled Git
2.56.1's, which the new rule also accepts. The three appended spellings were not observed under Git 2.56.

### A.4 The re-baseline of the rolling test

`tests/test_m14_repair_scope.py` (ruling item 2):
- `BASE` moves to `4d5a7781929dbe83e2ee31d27ea1e453c590e1d0`. The first commit after it, and while it is uncommitted
  the working-tree change against it, must change exactly this follow-up's paths, each status M:
  `docs/decisions/0051-m14-prefreeze-repair.md`, `tests/test_m14_repair_git_preflight.py` and
  `tests/test_m14_repair_scope.py`. `scripts/mutants.toml` is unchanged: no kill node or match text had to follow
  (ruling item 3). No mutant names the boolean-grammar test, and the `old` text of every mutant of the scope test
  (`M14R-7` to `M14R-12`) is unchanged.
- A closed pin fixes `9cc37b4..4d5a778` to exactly the 33 repair paths with their A/M statuses, and `9cc37b4` as the
  repair commit's only parent; a disposable-repository self-test proves the pin refuses an extra, missing or re-statused
  path and a wrong parent. A changed repair commit has another hash, so `4d5a778` is then no ancestor of `HEAD`, and the
  rolling test refuses it.
- The three later templates (Revision 6, the CLAUDE.md update, the image-lock commit, in that order) and the rule that
  every commit after the image-lock commit fails are unchanged.
- The component pins, the class-member pins and the `cli.py` classification now read the closed interval
  `9cc37b4..4d5a778` directly. Before, they read `BASE` and the first commit after it, which were the same two commits
  once the repair was committed. Decision 0050's closed pin (`ffe2b7f..9cc37b4`) is unchanged, and the no-merge check
  now runs from `3a890ec` to `4d5a778`.

§3.1's description of the rolling test (the working-tree change against 9cc37b4, the first commit after 9cc37b4) is
superseded by this re-baseline. Its account of the three templates and of every commit after the image-lock commit still
holds.

### A.5 Correction

The opening paragraph ("State of this record") says that F-4's test comes "with mutant `M14R-85` beyond §4's table". That
statement is stale: §4's table has the row `85 | full-range review F-4: an unprintable root .gitignore pattern is never
printed`, so `M14R-85` is in §4's table. The paragraph is left as it was; this amendment corrects it.

### A.6 Closure condition

Per the ruling, the repair pass counts as closed only when exact-SHA CI on this follow-up commit passes, with the history
pins run unskipped and the 250-unit duration printed.

## Amendment, 2026-12-28: owner ruling LOCKFIX-1 (the image-lock commit and the suite's lock assertions)

**Status:** Recorded (2026-12-28) in the one test-only follow-up commit after the CLAUDE.md commit
`c2dcfaeb96210331da561e0f22ea537e13882210`, before HIST-3. **It does not amend Decision 0047.** The text above this
amendment, the CI-FIX-1 amendment included, is unchanged. No production file, configuration file, Gate-v1 dependency,
`CLAUDE.md` or design text changes: Gate v1 stays byte-identical to `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`, and
every file outside the five paths of B.4 stays byte-identical to `c2dcfae`.

### B.1 The ruling, word for word

Source: `~/SafeOps-backups/m14-lockfix-prompt/M14-LOCKFIX-PROMPT.md`, SHA-256
`386119d64cdf6ff17d81b5f908be218cb6fdff9748d3a7bf1a2f2add76cbc7d4` (10043 bytes), §1. It is quoted from its recorded
file, `~/SafeOps-backups/m14-lockfix/s00/owner-ruling-lockfix-1.md` (2416 bytes, SHA-256
`ff5d280dfd829f67c499026ac990c0fafcdc05a5f5229b59ff676c7006f021b7`), section "Ruling text shown (verbatim)". The owner
approved it without change on 2026-12-28 ("I approve owner ruling LOCKFIX-1 exactly as written.", recorded in the same
file).

> Owner ruling LOCKFIX-1 (2026-12-28). This does not amend Decision 0047.
>
> 1. B-1 (runbook refresh, 40-findings.md). I authorize one test-only follow-up commit after c2dcfaeb96210331da561e0f22ea537e13882210, before HIST-3, so that the image-lock commit can pass make test and exact-SHA CI. It may change only: (a) the three assertions that the real config/campaign-images.json is absent (tests/test_m14b2_freeze.py, tests/test_m14b3b1_rebuild.py, tests/test_m14b3b1_integration.py), so that they accept the lock when it is absent, or present, tracked in Git, unchanged from HEAD and valid under the production lock parser, and never let a test create, modify or delete it; (b) tests/test_m14_repair_scope.py, re-baselined to this commit, so that the only commit allowed after it is the image-lock template commit, and every commit after the image-lock commit still fails; (c) one amendment appended to decision 0051 that records this ruling word for word. No production file, configuration file, Gate-v1 dependency, CLAUDE.md or design text changes. The full suite must also pass in a clone with a synthetic valid lock committed. The commit is reviewed independently before it is pushed, and needs green exact-SHA CI.
> 2. OD-2 (stale operation lock). A leftover .campaign-operation.lock or .qualification-operation.lock is a mutex, not evidence. After a crash, I may remove it by hand only after confirming that no SafeOps or campaign process is running, and I record that removal word for word (time, path, process check) in the evidence folder of the session that resumes. Nothing else under data/campaign/ or data/qualification/ is ever edited, moved or deleted by hand.
> 3. N-8 (archives). After the freeze, after the qualification and after replay, I keep a verified gzip archive of data/campaign/m14/ and data/qualification/m14/ with its size and SHA-256, locally and in an off-laptop copy, as in M11C and M11D.

Items 2 and 3 are operating rulings for the live steps; they change no file.

### B.2 The cause (B-1)

The runbook refresh at `c2dcfae` (`~/SafeOps-backups/m14-runbook-refresh/40-findings.md`, finding B-1) found three
offline tests that assert the real repository has no `config/campaign-images.json`:
`tests/test_m14b2_freeze.py::test_no_authoritative_freeze_is_in_the_repository`,
`tests/test_m14b3b1_rebuild.py::test_ordinary_quarantine_needs_no_campaign_lock` and the last assertion of
`tests/test_m14b3b1_integration.py::test_the_whole_b3b1_authority_flow`. The image-lock commit (step 4 of the remaining
sequence; OQ-17 (b): exactly `A config/campaign-images.json`) would make all three fail in a fresh clone and in exact-SHA
CI, and the rolling test allowed no commit to fix them, before the lock commit or after it (OQ-17 (e)). The pre-freeze
assumption of those three assertions was stale. The freeze tool, admission and the campaign code are unaffected.

### B.3 The assertions (ruling item 1 (a))

One shared test helper, `real_lock_problems(repo)` in `tests/test_m14b2_freeze.py`, returns every reason the
repository's own lock is unacceptable. It returns none when the lock is absent from `HEAD`, the index and the working
tree together, or when it is a regular file that is tracked at `HEAD` as a `100644` blob, whose index entry is that blob
at stage 0, whose working-tree bytes equal that blob byte for byte, and which
`safeops.experiment.campaign.freeze.parse_image_lock` accepts. When the working-tree path does not exist, it reads
`HEAD` (`ls-tree`) and the index (`ls-files --stage`) through the same Git read, and returns none only if both reads
succeed and find no entry: a lock tracked at `HEAD` but missing from the working tree, the same deletion staged, and a
lock present only in the index each yield a problem, and a Git failure is a problem, never a pass. A symlink, an
untracked lock, a staged or unstaged modification, or a lock the parser rejects each yields a problem. The helper only
reads: no test creates, modifies or deletes the real lock. Its Git reads go through
`safeops.experiment.source_tree.git_argv` (the repository fixed by `--git-dir` and `--work-tree`, `--no-optional-locks`)
with `-c core.fsmonitor=false -c core.excludesFile=/dev/null -c core.attributesFile=/dev/null` (the platform null
device, as in `source_tree.STATUS_ARGV`), and an environment that is `source_tree.reader_env()` (the seven location
variables removed) without `GIT_CONFIG`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS` and `GIT_CONFIG_SYSTEM`, plus
`GIT_CONFIG_NOSYSTEM=1`, `GIT_ATTR_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`, so no system, global or XDG
configuration and no user-level excludes or attributes file (the default XDG `git/ignore` and `git/attributes`) is read
(issue #12's pattern is not repeated). The lock bytes are compared with `git cat-file blob`, which applies no filter.
Self-tests beside it, each in a throwaway Git repository under `tmp_path` with every Git command (`init`, `add`, `rm`,
`update-index`, `commit` and the reads) through the same Git invocation, cover the absent lock, a committed unchanged
valid lock, an invalid, untracked, working-tree-modified, index-modified or symlinked lock, a valid lock committed with
mode `100755`, a lock deleted from the working tree, its deletion staged, a lock present only in the index, and a Git
failure, each with its intended reason.

Each of the three assertions now asserts `real_lock_problems(<repository root>) == []`. Every other assertion in the
three tests is unchanged, `data/campaign/m14/freeze.json` absent included. The integration test's flow forbids any
subprocess (`no_processes`); after its last flow assertion it lifts only that guard, restoring exactly the
`subprocess.run` and `subprocess.Popen` it patched (its own `MonkeyPatch`), for the helper's read-only Git read. The
flow itself still runs with no subprocess, and the conftest provider and cluster guards and the environment stay as they
were.

### B.4 The re-baseline of the rolling test (ruling item 1 (b))

`tests/test_m14_repair_scope.py`, in CI-FIX-1's form:
- `BASE` moves to `c2dcfaeb96210331da561e0f22ea537e13882210`. The first commit after it, and while it is uncommitted
  the working-tree change against it, must change exactly this follow-up's paths, each status M:
  `docs/decisions/0051-m14-prefreeze-repair.md`, `tests/test_m14_repair_scope.py`, `tests/test_m14b2_freeze.py`,
  `tests/test_m14b3b1_integration.py` and `tests/test_m14b3b1_rebuild.py`. After it, the only commit allowed is the
  image-lock template commit (exactly `A config/campaign-images.json`, valid under the lock grammar), and every commit
  after the image-lock commit fails, whatever it contains (OQ-17 (e), unchanged).
- The pure rolling function takes the template index it starts from: CI-FIX-1's rule is the CI-fix commit, then the
  templates from Revision 6; LOCKFIX-1's rule is the LOCKFIX-1 commit, then the templates from the image lock. The
  template definitions and their order (OQ-17 (a), (b)) are unchanged.
- The commits already made stay accounted for. A closed chain fixes `4d5a778..c2dcfae` to exactly `2850aec` (CI-FIX-1:
  exactly its three paths), `72f2605` (exactly `M docs/safeops-design.md`, the Revision-6 template, marker included) and
  `c2dcfae` (exactly `M CLAUDE.md`), each with its predecessor as its only parent and with no merge, and checks it under
  CI-FIX-1's rule. The closed pins of the repair commit (`9cc37b4..4d5a778`) and of Decision 0050's commit
  (`ffe2b7f..9cc37b4`), the component and class-member pins, and the Gate-v1 blob pin are unchanged; the no-merge check
  now runs from `3a890ec` to `c2dcfae`.
- Self-tests of LOCKFIX-1's rule cover the allowed sequences, every commit between the LOCKFIX-1 commit and the lock
  (Revision-6, CLAUDE.md, decision, test-fix and empty commits), a second path in the LOCKFIX-1 commit, an invalid,
  modified or widened lock, and every commit after the lock; a disposable-repository test reads the same through the
  real Git plumbing with the lock helper's neutral Git: every Git command it runs (the fixture's, the test's,
  `collect`'s and `m14b4b_pin.require_commit`'s `cat-file -e`) takes the helper's options and its environment, so no
  system, global or XDG Git configuration, no user-level excludes or attributes file, and no inherited location or
  configuration variable is read. The pins stay unskipped in CI
  (`fetch-depth: 0`; `m14b4b_pin.require_commit`).
- `scripts/mutants.toml` is unchanged. The `old` text of every mutant of the scope test (`M14R-7` to `M14R-12`) still
  occurs exactly once, and each kill node still exists and still runs CI-FIX-1's rule, which the closed chain still
  applies.

The CI-FIX-1 amendment's A.4 (the rolling test's `BASE` at `4d5a778`, the first commit after it the CI-fix commit) is
superseded by this re-baseline; its account of the templates, of every commit after the image-lock commit and of the
closed repair pin still holds.

### B.5 The files changed

Exactly the five paths of B.4. The commit is test-only: the frozen classifier classifies each changed path as code
M11C never exercised, invalidating no C1–C4 family.

### B.6 The CLAUDE.md sequence

`CLAUDE.md`'s "Next, in order" list does not show this commit: it puts the image-lock commit directly after the
CLAUDE.md commit and calls it the last commit the rolling test allows. On that point it is superseded by this
amendment: the LOCKFIX-1 commit comes after the CLAUDE.md commit and before HIST-3, and the image-lock commit is still
the last commit the rolling test allows. `CLAUDE.md` is not changed (ruling item 1).

### B.7 Conditions

Per the ruling, the full suite must also pass in a clone with a synthetic valid lock committed; the commit is reviewed
independently before it is pushed, and needs green exact-SHA CI.

## Amendment, 2026-12-29: owner ruling IMAGEFIX-1 with amendment A1 (reproducible built images; the image lock at the manifest digest)

**Status:** Recorded (2026-12-29) in the one follow-up commit after the PLATFIX-1 commit
`c913ebd4d8c1576c8df6eafdd5476b260913d159`, before the image lock. **Neither the ruling nor amendment A1 amends Decision
0047.** The text above this amendment is unchanged. No Gate-v1 code, no configuration file other than
`config/desired_state.yaml`, no design text and no `CLAUDE.md` changes: the 17 Gate-v1 code files and the five other
Gate-v1 configuration files stay byte-identical to `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`. The one configuration
change is `config/desired_state.yaml`, limited to its four testbed `image:` lines under amendment A1, as the owner review
that 0047 provides for a Gate-v1 dependency change (0047 §5 and the M14B scope list's "STOP FOR OWNER REVIEW BEFORE THAT
CHANGE").

### C.1 The ruling, word for word

Source: `~/SafeOps-backups/m14-imagefix-prompt/M14-IMAGEFIX-PROMPT.md` (12448 bytes, SHA-256
`c808b396d7f6b4a99d30f9308694fc529ddcfd168a36d67f79796cea2c58941e`), §1. It is quoted from its recorded file,
`~/SafeOps-backups/m14-imagefix/s00/owner-ruling-imagefix-1.md` (3113 bytes, SHA-256
`5cab1cabda9265bdb4443bf7f608d6a622d122ca7bd240ac1dfd42d9821a25da`), section "Ruling text shown (verbatim, prompt lines
29-34)". The owner approved it without change on 2026-12-28 UTC (2026-12-29 IST): "I approve IMAGEFIX-1", recorded in
the same file.

> Owner ruling IMAGEFIX-1 (2026-12-29). This does not amend Decision 0047.
>
> 1. Reproducible built images. Live step 3 and the rebuild check found that the two SafeOps-built images are not reproducible without the BuildKit cache: `useradd` stores the build day in `/etc/shadow`, and `pip install` stores the install time in each `.pyc` header, because `testbed/Dockerfile` does not pass `SOURCE_DATE_EPOCH` to its RUN steps. `testbed/Dockerfile` is amended so that every RUN step sees the build's `SOURCE_DATE_EPOCH` (for example by declaring `ARG SOURCE_DATE_EPOCH` in the base stage), and so that no file content depends on the build's clock time, with no change to the services' code, dependencies, base image or runtime behaviour. Two `--no-cache` builds at different times must give byte-identical archives for both images.
> 2. Lock digest. Decision 0051 §2's R-A is amended for the lock's value only: every R-A acceptance check stays; each built entry must also carry a `manifest_digest` of the form `sha256:<64 lowercase hex>`, different from its `index_digest`, or the whole lock refuses; the lock records each built image at that `manifest_digest`, which is what the node's tag row carries. Chart images, R-B and N-9 are unchanged; no admission, rebuild, quarantine, freeze or bootstrap code changes; run records keep the index digest as provenance; 0049 §4's "by the digest the pods report" no longer applies to the two built images.
> 3. I authorize one follow-up commit after `c913ebd4d8c1576c8df6eafdd5476b260913d159`, before the image lock, that may change only: `testbed/Dockerfile`; `safeops/experiment/campaign/execution/final_freeze.py` (`lock_from_observation` and its docstring); the tests that cover the lock writer, corrected to the live listing shape, and tests that must change because of these two changes; `scripts/mutants.toml` (moved lines and new mutants); `tests/test_m14_repair_scope.py`, re-baselined so that the only commit allowed after this one is the image-lock template commit and every commit after the image-lock commit still fails; and one amendment appended to decision 0051 that records this ruling word for word. No Gate-v1 dependency, configuration file, design text or CLAUDE.md changes. The commit is reviewed independently before it is pushed, and needs green exact-SHA CI.
> 4. Because the built images change, live steps 1 (HIST-3), 2 and 3 are repeated after this commit, before the freeze. Step 3's hand-check must show all seven keys equal, with the built images at their tag-row manifest digests, or it stops.

### C.2 Amendment A1, word for word

Source: `~/SafeOps-backups/m14-imagefix-2-prompt/M14-IMAGEFIX-2-PROMPT.md` (14006 bytes, SHA-256
`d62a74c8fde609e95b8aa316253b120eacc34f16174d37f19003d2b3411c2ba2`), §1. It is quoted from its recorded file,
`~/SafeOps-backups/m14-imagefix-2/s00/owner-amendment-a1.md` (2139 bytes, SHA-256
`acc39b1bec02feb6e83f3b7069006a8afd95fef9d6798f45d19b9521a9668306`), section "Amendment text shown (verbatim, from the prompt's
§1)". The owner approved it without change on 2026-12-28 UTC (2026-12-29 IST): "I approve A1", recorded in the same
file.

> Amendment A1 to owner ruling IMAGEFIX-1 (2026-12-29). This does not amend Decision 0047. The first IMAGEFIX-1 session found that `testbed/Dockerfile` is an input to the built images' content tags (decision 0007), so the Dockerfile change in item 1 changes the testbed image tag, and `config/desired_state.yaml`, which records that tag on four `image:` lines and is one of Gate v1's pinned configuration dependencies, must be regenerated. Item 3 is amended to also allow: `config/desired_state.yaml`, regenerated only by `make desired-state`, with exactly the four testbed `image:` lines changing to the new tag and no other byte changing; and, in `tests/test_m14_repair_scope.py`, the Gate-v1 configuration pin for `config/desired_state.yaml` updated to its new blob, with every other Gate-v1 pin unchanged. This changes a Gate-v1 configuration dependency. Decision 0047 provides for exactly this: a change to a Gate-v1 dependency stops for owner review before it is made (0047 §5 and the M14B scope list's "STOP FOR OWNER REVIEW BEFORE THAT CHANGE"). This amendment is that owner review, given under 0047's own provision, so it does not amend 0047. 0047's binding pre-M14 boundary is kept: Gate-v1 code stays byte-identical to `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`. The image tag enters no Gate-v1 feature, requirement or conflict rule, which the candidate must prove. Run records' `desired_state_hash` changes accordingly; all campaign records are written after this change. No other configuration file, no Gate-v1 code, no design text and no CLAUDE.md changes.

The first IMAGEFIX-1 session stopped before any edit for exactly this reason
(`~/SafeOps-backups/m14-imagefix/s01/02-blocker.md`; its manifest `99-sha256.txt`, 27 entries, SHA-256
`8095765162035bf713f135161af36990ef1fea76e1a10c03c668be8703bf908f`).

### C.3 The evidence

- `~/SafeOps-backups/m14-imagefix-investigation/` (manifest 49/49; `40-findings.md`): `final_freeze image-lock` locked
  the two SafeOps-built images at their OCI index digest (`index_digest`, the digest their pods report through kind's
  `import-YYYY-MM-DD` row), while the node's tag rows, which the admission image reading, `verify_bootstrap` and the
  quarantine check read, carry the index's single manifest digest (`manifest_digest`).
- `~/SafeOps-backups/m14-live/s03/` (manifest 14/14; `10-hand-check.md`): live step 3's offline hand-check matched 5 of
  the lock's 7 keys; both built images mismatched.
- `~/SafeOps-backups/m14-image-rebuild-check/` (manifest 10/10; `40-results.md`): a cached rebuild reproduced the
  recorded digests, a `--no-cache` rebuild changed all three digests of both images. Only the RUN layers differed:
  `useradd` wrote the build day into `/etc/shadow`, and `pip install` wrote the install time into every compiled `.pyc`
  header, because `testbed/Dockerfile` declared no `ARG SOURCE_DATE_EPOCH`, so the RUN steps never saw the build's
  `--build-arg SOURCE_DATE_EPOCH=0`.
- `~/SafeOps-backups/m14-imagefix/` (manifest 27/27): the ruling's approval record and the first session's blocker.
- This candidate's proof: `~/SafeOps-backups/m14-imagefix-2/`.

### C.4 The Dockerfile (ruling item 1)

One line is added to the base stage, directly after its `FROM`:

```
ARG SOURCE_DATE_EPOCH
```

It declares the build argument that bootstrap already passes (`--build-arg SOURCE_DATE_EPOCH=0`, decision 0007), so
every RUN step of the base stage, and of the testbed and loadgen stages built `FROM base`, which inherit it, runs with
`SOURCE_DATE_EPOCH=0` in its environment (BuildKit records it in each RUN step's history as `RUN |1
SOURCE_DATE_EPOCH=0`). Two effects follow, and nothing else changes:
- `useradd` (shadow-utils) takes the date of the last password change from `SOURCE_DATE_EPOCH`; at 0 it leaves the field
  empty (password ageing disabled) instead of writing the build day. The `app` entry of `/etc/shadow` is
  `app:!::0:99999:7:::` in every build. The account stays locked (`!`) with the `nologin` shell; the container runs as
  UID 10001 directly and never authenticates, so nothing reads the field.
- `py_compile`, which `pip install` uses for the `.pyc` files it compiles, writes checked-hash `.pyc` files when
  `SOURCE_DATE_EPOCH` is set (PEP 552): the header holds the source's hash instead of the install time. Python still
  validates each `.pyc` against its source at import; the code compiled, the packages installed (`--require-hashes`)
  and the service code are unchanged.

No other step needed a change: the base image is pinned by digest, the COPY layers and the image configuration were
already deterministic (`rewrite-timestamp=true`, epoch-0 creation time). The content tags (decision 0007; the
Dockerfile is an input of both) become `safeops-testbed:53f1d04908d3` and `safeops-loadgen:a848f01d0eef`.

### C.5 The lock writer (ruling item 2)

`final_freeze.lock_from_observation` (and its docstring) only. Every R-A acceptance check stays: a built image's running
image ids must name its own repository or kind's import repository, and their digest must be the `index_digest`
bootstrap computed for it. In addition each built entry must carry a `manifest_digest` that is a string of exactly the
form `sha256:<64 lowercase hex>` and differs from its `index_digest`; otherwise the whole lock refuses (an integrity
failure, "has no manifest digest of its own"). The lock records each built image at that `manifest_digest`. Chart
images, R-B and N-9 are unchanged, and no admission, rebuild, quarantine, freeze or bootstrap code changes. The module
docstring is unchanged: its account of the running check ("every built image must be running at its built index
digest") still holds.

### C.6 The desired state and Gate v1 (amendment A1)

`config/desired_state.yaml` was regenerated by `make desired-state` (`python -m safeops.environment.desired write`, which
renders the committed manifests and the topology offline and contacts no cluster) in a contained clone, and only that
file was copied into the checkout. It differs from `c913ebd` in exactly its four testbed `image:` lines,
`safeops-testbed:f94176c42488` to `safeops-testbed:53f1d04908d3`; its blob is now
`36403c952805bd6acae6d183b783597f0b1f05ac` (at `90c6e9d` and `c913ebd`: `f219b43844b81fb5d092b76e5b30cedd2139bcfc`).
`tests/test_m14_repair_scope.py`'s `GATE_V1_CONFIG_BLOBS` pins the new blob; the pin count stays 23 and every other pin is
unchanged. No Gate-v1 code file reads `config/desired_state.yaml`. The one container-image read in Gate v1, in
`rollback_reverts_observed_change` (`safeops/features/evidence.py`), compares the images of two rollout-history revisions
taken from the agent's trajectory, for equality only, so the tag's value enters no feature, requirement, conflict rule or
score. The Gate-v1 feature vectors and scores of the fabricated Gate-v1 acceptance corpus and of the M12 feature tests
are identical, value for value, under the old and the new desired state (proof in this candidate's evidence folder). Run records'
`desired_state_hash` changes accordingly; every campaign record is written after this change.

### C.7 Tests and mutants (ruling item 3)

`tests/test_m14b4b_final_freeze.py`: the built-image fixtures now have the live shape (each built entry carries a
manifest digest other than its index digest; in the node listings, kind's import row carries the index digest the pods
report, and the tag row and the bare config-id row carry the manifest digest, type `image.manifest.v1`), and the
expected locks hold the manifest digests. New cases: a built entry whose manifest digest is missing, null, not a string,
empty, equal to its index digest, upper-case, short, long, without its algorithm, of another algorithm, carrying a
repository or a trailing newline refuses the whole lock; a built image running at its manifest digest instead of its
index digest refuses it (R-A unchanged); and the live step-3 shape (live step 2's listing, row for row in its shape,
with synthetic digests, and its observation) gives 7 of 7, where the index-digest lock gives the old 5 of 7. No other
test needed a change.

`scripts/mutants.toml`: five new mutants, `M14IFX-1` to `M14IFX-5` (the manifest digest not recorded; the equality,
format, type and whole-value checks removed or weakened), each killed. No existing entry had to move.

### C.8 The re-baseline of the rolling test (ruling item 3)

`tests/test_m14_repair_scope.py`, as LOCKFIX-1 and PLATFIX-1 did it: `BASE` moves to `c913ebd`; the first commit after
it, and while it is uncommitted the working-tree change against it, must change exactly the seven paths of C.9, each
status M; then only the image-lock template commit is allowed, and every commit after the image-lock commit fails,
whatever it contains (OQ-17 (e), unchanged). PLATFIX-1's commit is now closed: `2e82e2e..c913ebd` is pinned to exactly
its five paths with `2e82e2e` as its only parent and checked under its rule, and its production pin (the Chaos Mesh
reader and its one constant) now compares those two fixed commits. Every earlier pin (`2850aec`, `72f2605`, `c2dcfae`,
`2e82e2e`, the repair commit and Decision 0050's commit) is unchanged and stays unskipped in CI. New pins: final_freeze.py
changes only in `lock_from_observation`; `testbed/Dockerfile` changes only by the one `ARG SOURCE_DATE_EPOCH` line after
the base stage's `FROM`; `config/desired_state.yaml` changes only in its four testbed `image:` lines, each the testbed
image's current content tag; and the 22 other Gate-v1 pins equal their `90c6e9d` blobs.

### C.9 The files changed

Exactly these seven paths, each status M: `config/desired_state.yaml`, `docs/decisions/0051-m14-prefreeze-repair.md`,
`safeops/experiment/campaign/execution/final_freeze.py`, `scripts/mutants.toml`, `testbed/Dockerfile`,
`tests/test_m14_repair_scope.py` and `tests/test_m14b4b_final_freeze.py`. The frozen classifier marks C1–C4 (the testbed
application, the desired-state projection and the campaign evidence core); `safeops campaign qualify` requalifies all
four in any case (step 8 of the remaining sequence).

### C.10 Conditions

Per the ruling, the commit is reviewed independently before it is pushed and needs green exact-SHA CI. Because the
built images change, live steps 1 (HIST-3), 2 and 3 are repeated after this commit, before the freeze; step 3's
hand-check must show all seven keys equal, with the built images at their tag-row manifest digests, or it stops.
`CLAUDE.md`'s "Next, in order" list does not show this commit; on that point it is superseded by this amendment, as by
B.6, and `CLAUDE.md` is not changed.
