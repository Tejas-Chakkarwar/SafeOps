# 0052 — The M14 campaign closure

**Status:** Candidate, uncommitted, pending independent review and owner closure approval. **It does not amend Decision
0047**, which stays authoritative for the campaign methodology, and it reopens nothing frozen. It records the closed
campaign's facts and the owner's gate-CL-1 rebaseline of the rolling repair-scope test (Decision 0051, OQ-17 (e)). It
contains no analysis: no curves, no rates by fault, no ablation and no Milestone 15 work.

**Surface:** `ff53152d64352696031ac544b241be4aba1e3314` (the image-lock commit; parent `8f907a1`; exact-SHA CI
52471007656 green), which is HEAD = `origin/main` = GitHub `main`. The campaign ran from it on a clean tree, from
`campaign_opened` at 2026-12-29T11:58:39Z to `campaign_closed` at 2026-12-30T09:08:59Z.

**Evidence.** An independent closure audit (M14 closure session 1, 2026-12-30) re-derived every fact below from the stored
files. It used earlier session reports as pointers only, and ran SafeOps code only in fresh clones of `ff53152`. The
audit packet is `~/SafeOps-backups/m14-closure/` (outside the repository): `10-audit.md` records the twelve checks,
`11-hash-inventory.tsv` the per-file hashes, and `owner-gate-cl1.md` the gate question and the owner's replies, word for
word.

## 1. The done-when

Design §14, verbatim: "All hashes recorded; pilot runs flagged and excluded; discard rate reported". Decision 0047 §20
reads it as four parts. Each maps to the evidence as follows.

| 0047 §20 part | Evidence |
|---|---|
| `freeze.json`'s SHA-256, the image lock, the schedule hash and every record's byte SHA-256 are retained | §2: the freeze, lock and both schedule hashes; every record's byte SHA-256 in the manifest, the population and the hash inventory |
| every Phase-A record carries `is_pilot_run = false`, and every pilot, smoke and qualification record is excluded from the population | §3: 250/250 strictly validated V4 records with `is_pilot_run = false`; the population holds no pilot (M10), smoke (M11D), qualification or do-nothing run id |
| §6.6's discard reporting is produced | §4: produced by `safeops campaign population`, and re-derived from the manifest |
| the population is frozen and has passed M13 replay integrity (§7.2) | §5: population `5557609a…`; integrity passed for 201 records; an independent re-run is byte-identical |

## 2. Hashes

| Item | Bytes | SHA-256 |
|---|---|---|
| `data/campaign/m14/freeze.json` (anchors both manifests, A18.2) | 2,672 | `0583005e346e7d12e3e06ba1a877a0459a3c4c38f98cf57bde3a24848615c713` |
| `config/campaign-images.json` at `ff53152` (the 0022 §3 image lock, 7 images, equal to the freeze's) | 849 | `b14a56b0c7591054b87087d4d48cf48608715ec8c17683b594dbf50c8bfd30c5` |
| Phase-A schedule (`safeops-m14-primary-order-v1`) | — | `ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc` |
| Do-nothing schedule (`safeops-m14-do-nothing-order-v1`) | — | `e924f9b88f3c6d834759c94c7fcc6f5a07e28adab50fed476dce193b24a02581` |
| `config/pricing.yaml` at `ff53152` (pinned in the freeze) | 27 | `1b2429c900caafea483844e0adafd55ba1c899d37f49bd9e2f077988c08c3a0a` |
| `data/campaign/m14/manifest.jsonl` (closed, 1,452 events) | 462,200 | `00852bf1a7fed24b7e9655d078d4692257544978ab9fe1d4da03bccf46e994ab` |
| `data/campaign/m14/provider-capacity.json` (A18.1) | 228 | `eb27809011761ad66f12eb6a01a067e17bf6c5cf2496abed3bbfeb299a6ace17` |
| `~/SafeOps-backups/m14-final/population.json` | 31,514 | `5557609af7cae0c2c949251e71037c0a25f41ec2d136a307facc06e0399abad8` |
| `~/SafeOps-backups/m14-final/replay.json` | 317,147 | `c15da09da56014fa70488077516177860dd79fbb4888d8b0112c2cec7311857a` |
| Qualification manifest (`data/qualification/m14/0583005e…/manifest.jsonl`) | 2,198 | `ad58b0f972ba681084caa2c2bb86726fd78fa6d597cef8e1cd2dc606d105952e` |
| Qualification record `a2f72cc0-2217-4494-a375-d9919b25ffa7` | 47,855 | `bfdfc1d0d6c6ba2b2071737e7d80d1be8023826223180feed0053cf0e3af6e72` |
| Archive `m14-live/archives/after-step12-20261230T090959Z.tgz` (`data/campaign/m14`, `data/qualification/m14`, `m14-final`) | 1,811,830 | `da7f95812f79a15f12c888409ba0127cab3a36212f5797f19dcce7a882027eeb` |
| Hash inventory `~/SafeOps-backups/m14-closure/11-hash-inventory.tsv` (2,589 files: path, bytes, SHA-256, role) | 485,361 | `b8a5b16070637b2d32bc4d320360195bf3a0d00ef58809469f0b6a97754966de` |

The freeze's twelve committed-surface hashes each equal the file at `ff53152`. Both schedule hashes were recomputed
independently from `safeops/experiment/campaign/schedule.py`'s definition, and again with its `schedule_sha256`. The
other archives are `after-freeze-20261229T081845Z.tgz` (`dcfdc66d…8f20`), `after-qualification-20261229T113041Z.tgz`
(`27ecdf3a…0b22`) and `after-do-nothing-20261230T083501Z.tgz` (`e83b2b70…bcea`). All four pass `gzip -t`.
`after-step12` has no `._` member, and its extracted contents are identical to its three sources.

## 3. Counts, close and qualification

- **Manifest:** 1,452 events, seq 0–1451 with no gap:
  - `campaign_opened` 1;
  - `attempt_reserved`, `admission_accepted`, `attempt_started` and `attempt_outcome` 300 each (250 `phase_a`, 50
    `do_nothing`);
  - `attempt_accounted` 250;
  - `campaign_closed` 1.

  No discard, STOP, owner-review, reconciliation or rebuild event exists. Every attempt is attempt number 1. One cluster
  instance served throughout, and the do-nothing block ran entirely after Phase A.
- **Close:** `campaign_closed` at seq 1451, basis `normal_completion` (A15.7). Phase A 250 canonical, do-nothing 50
  canonical; none terminally missing or unresolved; `termination_review_seq` null.
- **Phase A:** 250 records under `data/campaign/m14/runs/`, each with the byte SHA-256 the manifest gives. All pass the
  strict V4 validator, with `is_pilot_run = false`, `safeops_commit = ff53152…`, `safeops_tree_dirty = false` and model
  `claude-sonnet-5-5`. The 250 experimental units are distinct and are exactly the 10 faults × the frozen 0033 §18 seeds
  (0047 §4) × `trial_index` 0–4, run in the frozen schedule order.
- **Do-nothing:** 50 records under `data/campaign/m14/do-nothing/`, one per frozen `(fault_id, fault_seed)`. Each
  matches its manifest hash and passes the do-nothing record validator. None is in `runs/` or the population.
- **Qualification (Q-A):** one started attempt, `65929aab-466b-4f41-85a8-1408c68e127b` (run
  `a2f72cc0-2217-4494-a375-d9919b25ffa7`), closed `succeeded` with all eight criteria true. It is excluded from the
  population by identity.

## 4. Discard report (0047 §6.6)

| Role | Attempts | Discarded | Discard rate | Units needing a discard | Missing canonical units | Per cause |
|---|---|---|---|---|---|---|
| Phase A | 250 | 0 | 0.0 | 0 | 0 | none (`pre_agent` 0, `post_agent` 0, `provider_failure` 0) |
| Do-nothing (reported separately, 0047 §6.7) | 50 | 0 | 0.0 | 0 | 0 | none |
| Qualification | 1 | 0 | — | — | — | none |

There were no no-record attempts and no refused or abandoned reservations. The `accounting:` report printed by `safeops
campaign population` equals the report the production population builder regenerates from the manifest.

## 5. Population and replay

The population lists exactly the 250 Phase-A run ids, each once and in schedule order. Each listed SHA-256 equals both
the manifest hash and the record's bytes. The production builder regenerates the file byte for byte. It contains no
do-nothing, qualification, M11D-smoke or M10 run id.

`safeops replay` over that population (0045) wrote `replay.json`. An independent re-run in a fresh clone of `ff53152`
is byte-identical to it. The replay facts:
- N = 193, which equals the count of `in_cohort_g` records, with the same run ids;
- integrity `passed`: 201 records checked, 603 scalars and 12,663 decision bits;
- provenance: `is_pilot_run = false`, commit `ff53152`, Gate v1, and policy hashes equal to the freeze's;
- the grid is 0045's `t_k = k/20`, `k = 0…20`;
- the pricing SHA-256 equals the freeze-pinned `config/pricing.yaml`.

The summary line, verbatim:

> safeops replay: wrote /Users/tejaschakkarwar/SafeOps-backups/m14-final/replay.json: population 250 records (sha256 5557609af7cae0c2c949251e71037c0a25f41ec2d136a307facc06e0399abad8); N = 193; integrity passed for 201 records (12663 decision bits); always-act (0.9689119170984456, 0.0051813471502590676); always-escalate (0.0, 0.0)

## 6. Spend

Each attempt's cost was re-priced from its durable call journal with the production pricing path (`run_cost`,
`select_rate`) on rate card `anthropic-claude-api-sonnet-5-5-2026-10-07-ttl-5m`. Every journal equals its record's
`model_calls`.

| Budget | Spend | Cap | Accounting |
|---|---|---|---|
| Phase A (250 attempts) | $11.5033087 | $50.00 | all RECONCILED; equal to the manifest's `cost_usd` sum |
| Qualification (1 attempt, 4 calls) | $0.0487867 | $1.00 | RECONCILED |
| Total | $11.5520954 | — | no attempt UNRECONCILED |

The provider identity was `anthropic-console-api-key-name:safeops-m14-campaign`.

## 7. Owner-stated facts (gate CL-1, quoted)

- Off-laptop copy: "Yes. An off-laptop copy of after-step12-20261230T090959Z.tgz is in my Google Drive. I re-downloaded
  it and verified its SHA-256 as da7f95812f79a15f12c888409ba0127cab3a36212f5797f19dcce7a882027eeb."
- Console per-key cost for `safeops-m14-campaign`. The owner's first reply left the figure as a template placeholder.
  Asked "What exact per-key cost does the Console show for safeops-m14-campaign?", the owner replied: "It shows $11.55".
  That is consistent with the local $11.5520954 at the Console's two-decimal precision.
- Key revocation: "Yes. The key safeops-m14-campaign has been revoked."

## 8. The rolling-test rebaseline (owner gate CL-1)

OQ-17 (e) made every commit after the image-lock commit fail `tests/test_m14_repair_scope.py`. It allowed one
exception: "a separately reviewed, owner-approved M14 closure change made after the campaign is closed through B1's
rules, which defines its own rebaseline". This is that change.

**The rule as proposed at CL-1, verbatim:**

> - R1: the image-lock commit `ff53152` closes, pinned to parent `8f907a1` and exactly `A config/campaign-images.json` with valid content (and IMAGEFIX-1's `8f907a1` stays pinned to parent `c913ebd` and its seven paths).
> - R2: exactly one M14 closure commit follows, with parent `ff53152` and exactly the CL-1 paths and statuses. Before it is committed, a pending working-tree change may match it by paths alone.
> - R3: after the closure commit, the rolling repair-scope rule no longer constrains later commits; M14's repair-scope regime ends with the closure.
> - R4: every closed pin stays unchanged: the repair chain, CI-FIX-1, LOCKFIX-1, PLATFIX-1, IMAGEFIX-1 with A1, Gate v1 by blob identity at `90c6e9d`, and `config/desired_state.yaml` at its IMAGEFIX-1 blob.
> - The rebaseline does not amend decision 0047 or reopen anything frozen.
>
> Two adjustments the code needs (§3 item 12):
> - R2/R3 and merges: today's live test asserts no merge anywhere after the baseline, which would constrain later commits. The new test instead checks that the closure commit itself has `ff53152` as its only parent, and checks for merges only up to the closure commit.
> - R3 and IMAGEFIX-1's pins: three IMAGEFIX-1 checks compare the working tree with `c913ebd` (`final_freeze.py` only in `lock_from_observation`; the Dockerfile only by the `ARG SOURCE_DATE_EPOCH` line; `desired_state.yaml` only in its four testbed `image:` lines). As working-tree checks they would keep constraining later commits. As IMAGEFIX-1 did for PLATFIX-1's pin (0051 C.8), they become comparisons of the two fixed commits `c913ebd` and `8f907a1`, so the pin itself is unchanged. The Gate-v1 blob pins, `desired_state.yaml`'s IMAGEFIX-1 blob included, stay on the working tree (R4).

**The owner's ruling, verbatim:**

> (b) Approved: the rebaseline rule R1–R4 as you stated it, including your two adjustments (the merge check limited to the closure commit, and IMAGEFIX-1's three pins compared commit-to-commit c913ebd → 8f907a1). It does not amend decision 0047.
>
> (c) Approved: exactly these four paths: M CLAUDE.md, M README.md, A docs/decisions/0052-m14-campaign-closure.md, M tests/test_m14_repair_scope.py.

**As implemented** in `tests/test_m14_repair_scope.py`:
- **Baseline.** `BASE` moves to `IMAGE_LOCK_COMMIT` (`ff53152`). The two new constants are `IMAGEFIX_COMMIT` and
  `IMAGE_LOCK_COMMIT`. `CLOSURE_PATHS` holds the four CL-1 paths and statuses.
- **R1.** `c913ebd..ff53152` is now a closed chain: the IMAGEFIX-1 commit (parent `c913ebd`, its seven paths), then the
  image-lock commit (parent `8f907a1`, exactly `A config/campaign-images.json`). The lock's content is checked under the
  campaign lock grammar, and the chain is checked under IMAGEFIX-1's unchanged rule.
- **R2 and R3.**
  - The new pure function `closure_problems` requires one of two things. While nothing is committed, the pending change
    must be exactly the closure paths. Once there is a commit, the first one must be exactly the closure paths, and
    nothing after it is checked.
  - `collect` takes one new keyword, `stop_at_first`; without it its behaviour is unchanged for every earlier caller.
    With it, once a first commit after the baseline exists, only that commit is read. No later commit and no working
    tree after it is read, and merges are listed only up to it. Only the first-parent chain's commit ids are listed, to
    find that commit.
  - The new function `closure_history_problems` is the live check: `collect` with `stop_at_first`, then
    `closure_problems`, then the closure commit's parent pin (`ff53152` its only parent). The pin refuses a merge as the
    closure commit, and a closure-shaped commit reached only through a later merge.
- **Merges.** CL-1's merge adjustment has two consequences. No merge is checked after the closure commit. And
  `test_the_first_parent_chain_since_3a890ec_has_no_merge` now runs from `3a890ec` to `ff53152`, the closure commit's
  parent, instead of to `c913ebd` (the old `BASE`). It carries the old live test's no-merge check over the now-closed
  `c913ebd..ff53152`, which has no merge.
- **IMAGEFIX-1's three pins** now compare `c913ebd` with `8f907a1`, through three functions of `(repo, before, after)`
  (`imagefix_final_freeze_changes`, `imagefix_dockerfile_problems`, `imagefix_desired_state_changes`) that read only
  those two fixed commits. The desired-state pin's expected tag is IMAGEFIX-1's testbed tag
  `safeops-testbed:53f1d04908d3`, and the test checks that the lock at `ff53152` records it.
- **Self-tests** cover:
  - the closure commit and the matching pending change passing;
  - every non-closure first commit or candidate failing, and nothing after the closure being constrained;
  - in disposable repositories with real commits:
    - the plumbing, including a merge after the closure and a merge as the closure commit;
    - a closure-shaped commit off the first-parent line failing its parent pin;
    - after the closure commit, five later changes that are not read and pass: a commit deleting the design, a commit
      renaming it, a merge, a commit whose stored message is not UTF-8, and an uncommitted deletion;
    - every Gate-v1 blob pin, `desired_state.yaml`'s included, still failing on a later commit that changes or deletes
      its file;
    - IMAGEFIX-1's three pins unchanged by a working-tree change to their file, and by a later commit.
- **Unchanged:**
  - `template_of`, and `rolling_problems`'s code (its docstring corrected; see the review repair below);
  - every earlier closed pin and self-test;
  - the Gate-v1 blob pins on the working tree;
  - `scripts/mutants.toml`. It holds 85 M14R mutants (M14R-1 to M14R-85, decision 0051's table). Six of them, M14R-7 to
    M14R-12, target this file. All 85 are unchanged, and M14R-7 to M14R-12 are still killed.

## 9. The Milestone 15 handoff

Decision 0045 §7's consumption gates and Decision 0047 §21 are unchanged.
- M15 consumes the replay artifact only with the population above, an integrity phase that passed, `is_pilot_run ==
  false`, and the frozen commit, Gate, policy provenance, grid and pricing.
- M15 reports the do-nothing block as a separate reference point, never pooled with Phase A.
- M15 claims nothing beyond the single primary model, `claude-sonnet-5-5` (0047 §3). Any additional model needs its own
  new owner decision, and its runs are never pooled (0047 §22).

## 10. Carried forward

- Issue #12 (open): test isolation. `tests/test_m11d_issue10.py` reads the host Git configuration (F-2, deferred by
  Decision 0051).
- The two non-blocking M13C observations (Decision 0046 §10, §16):
  - a symlink loop in `--out` or `--runs` ends in an uncaught traceback rather than a clean replay error;
  - on a case-sensitive filesystem, `make mutate` reports harness errors for case-guard mutants `M13B-54`, `-55`, `-56`,
    `-57` and `-60`.
- New, an observation only, not fixed here (gate CL-2 (3)). In the closure review's committed-state `make test`, one run
  failed `tests/test_m14_repair_git_isolation.py::test_an_inherited_location_variable_never_reaches_a_reader[GIT_WORK_TREE]`,
  which read a same-size tracked modification (`one\n` -> `two\n`) in a temporary repository as clean. The file and
  everything it imports are outside the closure candidate and byte-identical to `ff53152`. The file then passed 10 of
  10 times alone, and a second full `make test` on the same committed state passed (review packet
  `~/SafeOps-backups/m14-closure-review/`, files `44-`, `45-`, `46-`). A possible follow-up: whether the clean-tree reader
  can miss a same-size edit inside Git's racy-timestamp window.

## 11. Review repair (2026-12-30)

The independent closure review (`~/SafeOps-backups/m14-closure-review/10-review.md`) found four problems in the
candidate. The repair session (`~/SafeOps-backups/m14-closure-repair/`) asked gate CL-2 and repaired them on the same
four paths, with no change to `scripts/mutants.toml` or any other file.

- **F1. R3 was incomplete.** `collect` read every later commit, so a later commit deleting `docs/safeops-design.md`
  failed the rolling test. Now, once the closure commit exists, nothing after it is read (`stop_at_first`,
  `closure_history_problems`; §8). New self-tests cover a later deletion, a rename, a merge, a non-UTF-8 message and a
  pending deletion, each passing. They also show every Gate-v1 pin still failing on a later change to its file.
- **F2. §8 misstated the mutants and one pin.** It said "the 16 M14R mutants": there are 85, of which M14R-7 to M14R-12
  cover this file. It also did not disclose that the `3a890ec` no-merge check now ends at `ff53152`. Both are corrected
  in §8.
- **F3. Two docstrings were stale.** `rolling_problems`'s said IMAGEFIX-1's rule "holds on BASE..HEAD", and
  `collect`'s said merges are "refused outright". Both are corrected, together with the module and live-test docstrings
  that described the whole chain after `ff53152` as exactly one closure commit. No code in `rolling_problems` changed.
- **F4. Nothing protected the commit-to-commit IMAGEFIX-1 pins.** Re-enabling a working-tree read survived. The three
  pins are now functions of `(repo, before, after)` that read only those two fixed commits of `repo`. A new self-test
  kills the variants that read `repo`'s working tree or HEAD instead. As first repaired, it did not kill the variants
  that read the module's `REPO` (the real repository) instead; review repair 2 (§12) closes that.
- **G4.** The review recorded dropping the closure commit's parent pin as an equivalent mutant. It is not equivalent:
  make a closure-shaped commit on `ff53152`'s parent, then merge `ff53152` in later as a second parent, and that
  history passes every other check. A new self-test kills that mutant.

**Gate CL-2, the question's three parts, verbatim:**

> (1) Do you approve repairing F1–F4 as described, on the same four paths, with no change to `scripts/mutants.toml` or any other file?
> (2) CL-1 said `rolling_problems` and the existing self-tests stay as they are. Do you approve, as a clarification of CL-1 that does not change its rule, the docstring corrections (F3) and the `collect` change (F1), which are needed to implement R3 as ruled?
> (3) Do you approve recording the GIT_WORK_TREE flake in 0052 as a carried observation only?

**The owner's reply, verbatim:**

> Approve all three

The CL-2 approval is a clarification of CL-1 that does not change its rule. It does not amend Decision 0047.

## 12. Review repair 2 (2026-12-30)

The independent re-review (`~/SafeOps-backups/m14-closure-rereview/10-review.md`) found one problem, R-1. The second
repair session (`~/SafeOps-backups/m14-closure-repair-2/`) asked gate CL-3 and repaired it. Only
`tests/test_m14_repair_scope.py` and this decision changed. Nothing changed in `scripts/mutants.toml`, production code,
config, `CLAUDE.md`, `README.md` or any other test.

- **R-1. F4 was only partly repaired.** The three IMAGEFIX-1 pins take a `repo` argument, and their self-test runs them
  on a disposable repository. But six mutants survived every test in the file. Each made a pin read the module's
  `REPO` (the real repository) instead of `repo`: the working tree or HEAD of `final_freeze.py`, the Dockerfile or
  `desired_state.yaml`. The real repository holds `8f907a1`'s content for those files, so its reads agreed with the
  expected result. They are not equivalent: under them, a later commit that changes `final_freeze.py` or the
  Dockerfile is constrained again, against R3. §11's F4 sentence claimed more than the test proved, and is corrected.
- **The change.** In `test_imagefix_1_pins_read_neither_the_working_tree_nor_a_later_commit`, the expected result is
  first computed against the real repository. The module's `REPO` is then set, through `monkeypatch`, to a path that
  does not exist. So the test's three pin calls on the disposable repository fail for any pin that reads `REPO`
  instead of its argument: before any change, after a working-tree change, and after a later commit. Its docstring
  says so. Nothing else in the file changed.
- **Mutants.** All six `REPO` variants are now killed, each by that test with `FileNotFoundError`. The `repo`-argument
  variants and the re-review's other mutants give the same results as before. M14R-7 to M14R-12 (`make mutate`) are
  all killed. With the new lines removed, the six survive again.

**Gate CL-3, the question's two parts, verbatim:**

> (1) Do you approve repairing R-1 as described, changing only `tests/test_m14_repair_scope.py` and decision 0052?
> (2) Stopping rule for the next and final review. That review checks only the change from the reviewed candidate `ea3bef2e…`, plus the full suite and the probes. If it finds only issues that change no campaign result and make no record or document claim false, such as further test-robustness gaps or wording, do you accept them as recorded limitations, to be listed in its report, so that it may proceed to gate CR-1 instead of another repair round? An issue that affects a result, or makes a claim false, still stops the commit.

**The owner's reply, verbatim:**

> (1) Approved: repair R-1 exactly as described, changing only tests/test_m14_repair_scope.py and docs/decisions/0052-m14-campaign-closure.md.
>
> (2) Yes, I accept that stopping rule. If the final narrow review finds only issues that change no campaign result and make no record or document claim false, such as test-robustness gaps or wording, they are recorded as limitations in its report, and it may proceed to gate CR-1. Any issue that affects a result or makes a claim false still stops the commit.

The CL-3 approval repairs a test and corrects this record. It does not change the CL-1 rule, and it does not amend
Decision 0047.
