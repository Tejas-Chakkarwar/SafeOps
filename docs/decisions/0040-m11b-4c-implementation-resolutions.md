# 0040 — Milestone 11B-4c implementation resolutions

**Status:** Accepted (2026-12-04) for §1–§5. These are **owner resolutions approved by Tejas Chakkarwar on 2026-12-04**, given by issuing the M11B-4c implementation prompt. They were made before any M11C live data, any cluster rebuild, any provider-backed smoke attempt and any provider billing observation. §6 records readings the code takes where 0033 §A1 or §A6 leaves the reading open; as first written, they stayed **open for the owner's explicit confirmation before the first M11D smoke attempt**. The owner later confirmed them: Readings 2 and 13 by the second owner amendment, and Readings 1 and 3–12 by the third (both 2026-12-04), so no decision 0040 reading remained open before M11D. The fourth owner amendment (2026-12-06, issue #10) was implemented at `720c83e` (exact-SHA CI 47726990301 green), pushed before its independent review, and independently reviewed and accepted 2026-12-06. Recorded after the events: the first and only M11D smoke attempt, `147dfab6-0f85-49f6-b59c-5334031620a8`, succeeded on 2026-12-07 UTC under these resolutions as amended; the independent M11D closure review has since accepted M11D.

**What it changes:** nothing in 0033 §A1's or §A6's scientific or accounting semantics. The smoke unit, the $1.00 cumulative cap, the $0.25 reservation, the three accounting states, the admission rule, the success criteria, the storage location, the requalification rule, the catalog, `k` and RunRecordV4 are unchanged. Decisions 0033–0039 and the design are not edited.

**Design refs:** §5, §11.8, §15 Rules 1, 8 and 12. **Decisions:** 0030 (cost method, rate card), 0031, 0033 (§18, §20.3, §A1, §A6), 0034 (V4, its amendment), 0039 (§4, the B-4b store and its lock).

**Where it lives:** `safeops/experiment/smoke/` (behind the information wall: `safeops.experiment` is a forbidden root). `protocol.py` holds the frozen unit and values; `evidence.py` the evidence models; `accounting.py` the scan; `journal.py` the durable journal and the guarded provider client; `coordinator.py` the attempt and the owner records. The CLI commands are `safeops smoke-status`, `smoke-attempt`, `smoke-declare-isolation`, `smoke-reconcile`, `smoke-unresolved`, `smoke-review-overrun` and `smoke-close-window`. None of them takes a fault, seed, variant, model, token or budget option.

## 1. (A) Durable attempt lifecycle

One attempt is one critical section under one exclusive lock (`data/qualification/m11d/v4-smoke/.smoke-attempt.lock`, B-4b's convention: created exclusively, never broken by the program; a person removes it only after confirming no smoke attempt or owner write is running). The steps, in order:

1. acquire the lock;
2. scan the persisted state from scratch;
3. check the M11C-qualified surface;
4. apply admission;
5. write, reload and validate the attempt-opened record;
6. run the attempt, journaling each call row;
7. write, reload and validate the attempt-close record;
8. release the lock.

Owner records take the same lock.

- **Attempt-opened is durable before any provider use.** It records:
  - the attempt id and its sequence number;
  - the start time;
  - the qualified commit, a clean tree, the infrastructure baseline and C1–C4's qualified states;
  - the frozen unit, with its variant id read from the production FaultSpec;
  - the provider, model and cache policy;
  - the isolation identifier and its declaration;
  - the admission snapshot.

  The guarded provider client refuses any request before this record is durable.
- **Each model-call row is durably journaled as it is recorded.** The production `ModelCallRecorder` is extended, not replaced: each row goes to the runner's own `model_calls` list and is written, reloaded and validated under `calls/NNNNNN.json`. All of that happens before control returns to the adapter, so it happens before any further request. The row is the production `ModelCallUsage` itself; there is no second call schema.
- **The attempt-close is durable.** It records:
  - the accounting result and the known cost, with the PARTIAL label where it applies;
  - the selected rate-card identity;
  - the failure stage and the bounded error;
  - §A1's fourteen criteria;
  - whether owner review is required;
  - the RunRecordV4 reference (path and sha256).

  The attempt is cleanly closed only once this record is written, reloaded and validated.
- **An attempt opened without a valid close is UNRECONCILED**, because a provider request may have been in flight. Missing journal rows are never read as $0.
- **A journal or close persistence failure forbids further provider requests.** The journal fails for good, and the recorder raises. Its exception is not the adapter's `ProviderAttemptError`, so nothing retries it. The guarded client refuses every later request, and the attempt path ends with no close.

## 2. (B) Provider isolation declaration

- **What it is.** An owner-entered, append-only record under `owner/isolation/`. It holds a non-secret identifier, the window start, and §A6's four confirmations, each of which must be true:
  - the identity is dedicated to the window;
  - no unrelated workload is expected to share it;
  - the non-secret identifier is known;
  - provider-side usage is inspectable.
- **When it is required.** A missing or invalid declaration refuses an attempt.
- **What it refuses.** An identifier shaped like a credential is refused, and so is any owner text containing the environment's provider key. The key is compared in memory only, never printed, hashed or written.
- **The identifier is immutable after the first attempt.** The coordinator refuses a different one, and a scan treats a later declaration with a different identifier as contradictory evidence, refusing admission. This prevents switching identity to evade the cap.
- **The window end is recorded when the smoke closes** (`smoke-close-window`, `owner/window-close/`). No attempt or declaration is accepted after it.

## 3. (C) Provider reconciliation

- **How it is entered.** As an owner-entered, append-only record under `owner/reconciliation/`. There is no billing or Admin API client, no Admin key and no second secret: the owner reads the provider's own records and enters what they say.
- **What it records:**
  - the attempt ids it covers;
  - the amount, as exact decimal USD;
  - the source (`provider`);
  - §A6's source category: `billing_record`, `usage_record`, `request_level_usage_or_cost_record` or `other_authoritative_provider_accounting`;
  - the isolation identifier;
  - a non-secret evidence note.
- **The owner may instead mark attempts UNRESOLVED** (`owner/unresolved/`).
- **An opened attempt without a valid close can be reconciled.** A provider-reconciliation record covering its id makes it RECONCILED with source provider. No close is fabricated. The original attempt-opened record, every journal row and the fact that no valid close exists are preserved unchanged as history. The reconciliation overlays the accounting resolution; it never rewrites the lifecycle.
- **Window-level coverage is explicit.** A record names exactly the attempts it covers, and its amount counts once. An attempt covered by two records is contradictory evidence, never summed.
- **UNRESOLVED is permanent and terminal.** Once any UNRESOLVED record exists:
  - the smoke budget is exhausted for this M11D window;
  - no later reconciliation, owner review, isolation declaration or close correction reopens it;
  - no "unresolve" operation exists.

## 4. (D) Over-$0.25 owner review

- **What blocks.** A RECONCILED or PARTIAL known cost above $0.25 blocks the next attempt. The amount is recorded whole and never clipped.
- **What lifts the block.** An append-only owner-review record (`owner/overrun-review/`) that names the attempt satisfies the overrun review boundary.
- **What a review never does.** The spend is unchanged by the review. A review reconciles nothing UNRECONCILED and cannot lift UNRESOLVED.

## 5. (E) Rate-card selection

- **The method.** The existing `select_rate` rule chooses the rate card from the attempt's provider, model and start date. It is reached through the repository's per-run method, `safeops.analysis.cost.run_cost`, over the attempt's durable rows.
- **Where the identity goes.** The selected rate-card identity (`RateRow.identity()`) is persisted in the attempt-close record.
- **When an attempt is RECONCILED with source local.** When every call is completely priceable from its own row, including an attempt with zero calls and a valid close. A row without usage, a missing counter or no matching rate-card row makes the attempt UNRECONCILED; whatever the rows do establish is its PARTIAL known amount.

## 6. Readings recorded for the owner's confirmation (open)

1. **"The commit at which C1–C4 are all qualified."** B-4b's `family_state` must return QUALIFIED for all four families at the current clean HEAD; the smoke's production wiring reuses the qualification harness's own `state`, `source` and infrastructure baseline.
   - Under §20.3/§A1, a HEAD that differs from the family runs' commit only by changes M11C never exercised stays QUALIFIED, and the attempt records that HEAD as its qualified commit.
   - A change touching any family's surface, an unreadable diff, another infrastructure baseline, a dirty tree or an unreadable state refuses.
   - The attempt also requires its RunRecordV4's `safeops_commit` to equal the qualified commit, with a clean tree, and HEAD to be unchanged when the attempt ends (criterion 9).
2. **The smoke package under B-4b's invalidation table.** `safeops/experiment/smoke/*` isn't in B-4b's table, so B-4b classifies it as shared: unknown paths are never preserving. A smoke-driven repair confined to it therefore invalidates all four families. That over-invalidates relative to §A1's "code M11C never exercised", but it is fail-closed. Changing it would change B-4b's table, which this pass doesn't do. B-4b's own guard (`tests/test_m11b4b_invalidation.py`, every tracked module classified on purpose) lists the six smoke modules explicitly as deliberately shared by default. The owner may add a never-exercised row with its own review. The smoke CLI commands are components of `safeops/cli.py`, whose unnamed components B-4b already classifies as invalidating nothing.
3. **Criteria 4 and 5 apply only to a gate-eligible proposal.** With no `valid_action` there is no extraction, gate or shadow scoring to traverse: §A1 says "wherever they apply", and no proposal is forced. These two criteria are then `not_applicable`; every other criterion always applies. The smoke succeeds when no criterion is `not_held`.
4. **Criterion 1 needs a provider response row.** A `provider_error` row alone doesn't show the request reached the provider.
5. **An attempt that ends before the agent stage** (a pre-run or pre-agent discard) is a closed attempt with zero calls, RECONCILED with source local at $0. Criterion 1 is not held. It counts in the attempt sequence.
6. **A reconciliation amount below the known amount is contradictory.** Each covered attempt's known amount is its local actual cost or its PARTIAL amount, and both are lower bounds on what was charged. Such a record is refused, and if written anyway, refuses admission.
   - A record may cover attempts that are already reconciled locally (window-level). Its amount then replaces their local amounts in the cumulative, counted once.
7. **Overrun units.**
   - A locally priced attempt whose actual or PARTIAL amount exceeds $0.25 is its own unit.
   - A provider-reconciliation record above $0.25 makes its covered attempts one unit.
   - A review satisfies a unit when it names every attempt in it.
8. **An interrupt during an attempt** (Ctrl-C or another BaseException) leaves it open, with no close: UNRECONCILED.
9. **An attempt directory with no attempt-opened record** and nothing else in it (or only its own rejected open) is not an attempt, because no provider request was possible. Any other evidence without a valid open refuses admission.
10. **Fail-closed evidence.**
    - Within one attempt: a missing, malformed or rejected journal row, or a rejected close, makes that attempt UNRECONCILED. That remains reconcilable from provider records.
    - Refusing admission, with no automatic recovery:
      - a close or a record contradicting its journal;
      - a malformed owner record, an unknown entry or an unsupported version;
      - duplicate or overlapping coverage;
      - an isolation contradiction.

    Evidence is never deleted to regain budget.
11. **The unit's trial index is 0.** `RunUnit` needs one, and the smoke has exactly one unit.
12. **Isolation dates.**
    - The latest declaration is the effective one, and re-declaring the same identifier is allowed.
    - Its window start must not be after any attempt's start.
    - The window end is the time `smoke-close-window` records it.

## Verification

Offline only: no provider, billing or Admin request, no cluster contact, no M11C run and no M11D attempt.

- **Where the tests are:** `tests/test_m11b4c_smoke.py` and `tests/test_m11b4c_accounting.py`, over `tests/m11b4c_fakes.py`.
- **What they run against:**
  - the real B-4b harness qualifying C1–C4 on a fabricated cluster;
  - the production runner and agent loop over the in-process SDK transport;
  - the real parser, extractor, gate, writer and V4 validator.
- **Fresh scans.** Every crash test rebuilds the state with a new coordinator.
- **Mutants:** `scripts/mutants.toml`, source "0040 …".

## Amendment, 2026-12-04: adversarial-review fixes

An adversarial review of the review candidate (`f364004`) found seven issues, fixed here before any independent review, smoke attempt or live data. §1–§5 and the §6 readings above are unchanged except where this says so; 0033–0039 are not edited.

1. **History is verified against its own evidence, not today's code.**
   - A close stores the whole rate-card edition it was priced under (`accounting.rate_row`, beside its identity). A scan reprices the durable rows under that stored edition. 0030's amendment §2 already says an attempt is valued under the edition effective at its start, and a later rate-card change never rewrites it.
   - A rate-card refresh or correction after an attempt therefore leaves its close valid. A stored edition that doesn't reprice the rows, or isn't a rate-card row, is still a contradiction.
   - The referenced RunRecordV4 is pinned by its sha256, and its ledger is compared from its bytes. If today's strict validator no longer accepts those unchanged bytes, that is a note, not a block: the close validated them.
   - Before, either kind of drift refused admission permanently, with no owner path.
2. **The executor audit stays in the attempt.**
   - The smoke runner's executor audit sink, which the executor and its writer share, is rooted at `attempts/<id>/executor-audit/`, never `data/executor_audit/`.
   - The coordinator refuses, before opening, a runner whose audit is rooted anywhere else (0033 §A1: every smoke attempt's evidence goes in `data/qualification/m11d/v4-smoke/`).
3. **A window can't start after an attempt it covers.** `smoke-declare-isolation` refuses a window start later than any existing attempt's start. Before, re-declaring the same identifier with a later start was accepted, and the scan then refused admission and reconciliation permanently.
4. **Every criterion is re-derived from stored evidence.**
   - The close stores the observations criteria 9 and 13 need: HEAD and tree state at the end, digests of the campaign directory and pilot-manifest state before and after, and whether the record is outside the campaign directory. §A1's criteria are a function of the journal, the record and those observations alone.
   - A scan derives the criteria again, and refuses a close whose statuses disagree, or whose failure stage isn't its discarded record's stage (CLAUDE.md's evidence-consistency invariant).
5. **Every owner free-text field refuses credential shapes.** UNRESOLVED, overrun-review and window-close notes now get the check the isolation and reconciliation text already had, not only the comparison with an exported key.
6. **A zero-call attempt needs no rate card.** Nothing was requested, so it is priced at $0 without reading the rate cards. An unreadable rate-card directory no longer makes it UNRECONCILED.
7. **`is_pilot_run` on the smoke record: reading 13, open for the owner's confirmation.**
   - The smoke's RunRecordV4 keeps the production writer's `is_pilot_run = true`. That flag means "before the Milestone 14 freeze, excluded from the final dataset" (`ProvenanceSource`), and the smoke is exactly that. It isn't the M10 pilot manifest.
   - §A1's "absent from M10 pilot accounting" is met structurally: the smoke never writes `.safeops/pilot-manifest.json` or `data/runs/`, and criterion 13 checks both.
   - No smoke-specific value is invented for a V4 field: V4 is unchanged.

**Tests:** in `tests/test_m11b4c_smoke.py` and `tests/test_m11b4c_accounting.py`, the review-fix sections. **Mutants:** `scripts/mutants.toml`, source "0040 review".

## Second owner amendment, 2026-12-04: terminal success, failure review, Readings 2 and 13

These are **owner resolutions approved by Tejas Chakkarwar on 2026-12-04**, given after the independent review of `e48ee41`, before any smoke attempt, M11C data or cluster rebuild. They are implementation and procedure resolutions within 0033 §A1/§A6, not new scientific or accounting semantics. 0033–0039 are unchanged. The original readings above are kept as written; this amendment records their status.

**A. A successful smoke is terminal.**
- 0033 §A1 requires one authentic M11D smoke record. Once the persisted evidence holds any attempt with a valid close whose evidence-derived result is `succeeded = true` (its criteria re-derived from stored evidence without contradiction), the M11D smoke is complete.
- No further attempt is admitted, whatever budget remains. Status reports `SMOKE SUCCEEDED`.
- There is no rerun because the authentic run naturally produced `no_action`, an escalation, a blocked proposal or no executor call, when the frozen criteria still make it successful.
- No overrun review, isolation declaration or provider reconciliation reopens it, and no failure review may be written once it is complete. A window-close record isn't created or required by success: window-close semantics are unchanged.

**B. The failure-review boundary.**
- Every attempt that didn't succeed needs an append-only owner failure review (`owner/failure-review/`, `safeops smoke-review-failure`) before another attempt may be considered. That covers:
  - a valid close with `succeeded = false`;
  - an unsuccessful runtime, provider or pre-agent close;
  - an opened or crashed attempt, including one later reconciled from provider records to RECONCILED with source provider.
- A review names exactly one known attempt with one disposition:
  - `repair`, naming the reviewed repair commit;
  - `no_repair`, with the owner's non-secret reason.
  Free text refuses credential shapes. Contradictory dispositions for one attempt are refused, and are contradictory evidence if found on disk.
- A review clears only "this failed attempt has not been reviewed". It never clears or overrides:
  - UNRECONCILED, UNRESOLVED or cap exhaustion;
  - malformed or contradictory evidence;
  - a missing or invalid isolation declaration;
  - the $1.00 cap, PARTIAL ≥ $1.00 or an unreviewed overrun;
  - M11C surface invalidation, a dirty tree or a HEAD not qualified for C1–C4;
  - an invalid repair commit;
  - terminal success.
- A raw open UNRECONCILED attempt stays blocked by the accounting rule whatever its review says. There is no force option.
- A `repair` review doesn't make an attempt admissible by itself. The repair still goes through B-4b's §20.3/§A1 invalidation: affected families must requalify, and the current clean HEAD must again be QUALIFIED for C1–C4.

**C. The repair commit.**
- A `repair` review's commit must be exactly 40 lowercase hex characters naming a real commit that is an ancestor of, or is, the current HEAD (`git cat-file -e <sha>^{commit}`, then `git merge-base --is-ancestor <sha> HEAD`).
- It is checked when the review is written, and again at every admission scan; validity at writing is never trusted later. Refused:
  - a short SHA, or arbitrary 40-character text;
  - a commit only on another branch;
  - a commit no longer in the current history.
- Anything unreadable fails.

**D. No review of a successful or unknown attempt.** A failure review naming a successful attempt or an unknown attempt is refused when written. If one is found during a scan, the evidence is contradictory: admission fails closed.

**E. Reading 2 (§6.2), confirmed: `safeops/experiment/smoke/` is code M11C never exercised.**
- The smoke package is M11D-only. 0033 §A1's frozen exception applies: a change confined to it doesn't invalidate M11C qualification.
- B-4b's invalidation table classifies `safeops/experiment/smoke/*` under "code M11C never exercised", replacing the shared-by-default entries. No other B-4b invalidation semantics change. A change to an M11C-exercised shared or family surface still invalidates exactly as before.
- **The import boundary is pinned.** A fresh-subprocess test imports `safeops.cli` and every `safeops.experiment.qualification` module, then asserts that no `safeops.experiment.smoke` module is in `sys.modules`. It must be a fresh process because pytest's own process has already imported the smoke modules. The smoke imports in `safeops/cli.py` stay lazy, inside the smoke command handlers; a top-level smoke import in the CLI, or in any qualification module, fails that test.

**F. Reading 13 (review amendment 7), confirmed: `is_pilot_run = true`.**
- The M11D smoke's RunRecordV4 keeps `is_pilot_run = true`. Per the provenance semantics and decision 0031, that means "before the Milestone 14 freeze, excluded from the campaign and final dataset until the freeze", which is correct for the qualification smoke.
- It doesn't place the smoke in the historical M10 pilot accounting dataset. The smoke is kept out of that structurally: it is never written to `data/runs/`, never added to the pilot manifest, and its evidence stays under `data/qualification/m11d/v4-smoke/`. Criterion 13 proves both.
- No code changes for this reading.

**Reading status.** §6 readings 2 and 13 are **confirmed** by this amendment. Readings 1 and 3–12 stay open for the owner's confirmation before the first smoke attempt.

**Tests:** `tests/test_m11b4c_review2.py`, plus the reworked B-4c tests: an attempt is followed by another only after an unsuccessful close and its owner failure review. **Mutants:** `scripts/mutants.toml`, source "0040 second owner amendment".

## Third owner amendment, 2026-12-04: remaining readings confirmed, M11B-4c closure

These are **owner resolutions approved by Tejas Chakkarwar on 2026-12-04**, at M11B-4c's closure. The independent review is complete, and the final reviewed implementation is `5c870c5a13074b8b3f3f4db217febdde040dd32c` (exact-SHA CI run 47467150664, success). This amendment changes no code, no reading's text and no earlier amendment. 0033–0039 are unchanged.

**Readings 1 and 3–12 (§6) are confirmed exactly as written above.** The text is not reinterpreted or rewritten:
- 1 "the commit at which C1–C4 are all qualified";
- 3 criteria 4 and 5 apply only to a gate-eligible proposal;
- 4 criterion 1 needs a provider response row;
- 5 an attempt that ends before the agent stage;
- 6 a reconciliation amount below the known amount is contradictory;
- 7 overrun units;
- 8 an interrupt during an attempt;
- 9 an attempt directory with no attempt-opened record;
- 10 fail-closed evidence;
- 11 the unit's trial index is 0;
- 12 isolation dates.

**Readings 2 and 13 stay confirmed** by the second owner amendment:
- Reading 2: `safeops/experiment/smoke/*` is code M11C never exercised.
- Reading 13: `is_pilot_run = true` is correct for the M11D qualification smoke.

**No decision 0040 implementation reading remains open before M11D.**

**Known deferred M11D hardening.**
- A repair failure-review currently proves that the repair SHA is a full landed ancestor of the current HEAD. It doesn't yet prove that the commit was absent from the failed attempt.
- This doesn't block M11B-4c closure. Owner failure-review records are written by hand, and the remaining check doesn't weaken the accounting, UNRESOLVED, budget, requalification or terminal-success boundaries.
- The hardening is tracked in GitHub issue #10 (https://github.com/Tejas-Chakkarwar/SafeOps/issues/10) and is required before the first real M11D attempt.

## Fourth owner amendment, 2026-12-06: the repair commit is absent from the failed attempt (issue #10)

These are **owner resolutions approved by Tejas Chakkarwar on 2026-12-06**, given by issuing the M11D prerequisite prompt, after M11C's completion and before the first real M11D provider attempt. No live provider observation informed them: no smoke attempt, provider request or billing read has occurred. They narrow the second owner amendment's C without rewriting it. The $1.00 cap, the $0.25 reservation, pricing, provider-isolation semantics, the frozen smoke unit, the model, MAX_TOKENS, the success criteria, the `no_repair` semantics and reconciliation are unchanged. 0033–0039 are unchanged.

**A. The rule.** A `disposition=repair` failure review satisfies the retry boundary only while both Git relations are proved:
1. `repair_commit` is an ancestor of, or is, the current HEAD; and
2. `repair_commit` is **not** an ancestor of, or equal to, the failed attempt's own recorded `AttemptOpened.qualified_commit`.

No `failed commit <= repair commit` requirement is added: a repair built on a side branch and merged later is valid.

**B. The relation is three-valued.** For `relation(ancestor, descendant)`:
- YES: both are full 40-hex SHAs, `git cat-file -e <sha>^{commit}` first proves each is a real commit, and `git merge-base --is-ancestor <ancestor> <descendant>` exits 0.
- NO: the same proofs, and `merge-base` exits 1.
- UNKNOWN: anything else, including a malformed or missing object, an object that isn't a commit, any other exit code, a timeout, an OSError, a subprocess error or any other inspection failure.

Only `repair -> HEAD = YES` **and** `repair -> failed = NO` satisfies a repair review. UNKNOWN never satisfies either side: a missing object, a Git error or a timeout is never proof of absence. The current HEAD is the concrete commit the repository surface reports, never a date or a lexical comparison.

**C. When.** The rule is applied when the review is written (refused, nothing written) and re-derived from the persisted `FailureReview.repair_commit`, the persisted `AttemptOpened.qualified_commit`, the current HEAD and the current history at every later status and admission scan, by any fresh coordinator. A review that once held stops holding when the history no longer proves both relations. No derived result is stored, and the evidence formats are unchanged.

**D. Implementation.** `safeops/experiment/smoke/accounting.py` (`Relation`, `relation_of`, `repair_review_holds`, used by `SmokeState.unreviewed_failures` and `admission_problems`) and `safeops/experiment/smoke/coordinator.py` (`commit_relation`, the production primitive replacing the two-valued `commit_is_ancestor`; `review_failure`). **Tests:** `tests/test_m11d_issue10.py`. **Mutants:** `scripts/mutants.toml`, source "0040 fourth owner amendment (issue #10)". This amendment implements GitHub issue #10 (https://github.com/Tejas-Chakkarwar/SafeOps/issues/10), the third owner amendment's known deferred hardening.
