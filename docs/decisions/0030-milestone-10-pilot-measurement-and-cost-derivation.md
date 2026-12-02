# 0030 — Milestone 10: what the pilot measures, and how LLM cost is derived without entering the record

**Status:** Accepted (2026-12-01), before Milestone 10. Settles how the pilot's cost number is computed, what else the pilot must report, and which carried requirements Milestone 10 discharges. Adds no field to any schema version. **Amended 2026-12-01 (review of `8277db9`):** §5's completeness rule is per priced class, not per attempt; the canonical rate edition and the `k` freeze are stated. See the amendment at the end. **Amended again 2026-12-01 (M10A-0 review):** §8's "0024 §7" row is a citation error; the Milestone 10 observation comes from 0024's 2026-11-23 late-window amendment. See the second amendment. **Amended 2026-12-02 (independent review of `d632a3b`):** §5's "cost per escalation" in the Phase A pilot, and the frozen escalation reporting constant. See the third amendment.
**Design refs:** §10.1 (the experimental unit and `k`), §10.5 (metrics, one denominator), §10.8 (freeze discipline), §14 (Milestone 10's done-when, verbatim), §15 rules 3 and 5, §18 open questions 2 and 4; decisions 0021, 0022, 0024, 0025, 0026, 0027, 0028

## Why this exists

Milestone 10's acceptance criterion names cost directly (§14, verbatim):

> 5 runs, 5 verified resets, pilot numbers for tokens, cost, runtime, variance; `k` chosen

So cost is not a new ambition. It is a frozen deliverable, and its principle is already decided. Decision 0026 §4.7 settled it in one sentence:

> No `cost_usd` field: store tokens, derive cost at analysis time from versioned pricing.

0026 §4 then built everything that makes the derivation possible — the per-attempt usage ledger with its four counters — and 0026 §3 chose a single cache TTL specifically so those counters stay "convertible to cost". What none of those sections specify is the conversion itself: which rates apply to which record, what happens when a record's usage is unknown, and over which population a cost figure is reported. Milestone 10 cannot be implemented without those three answers, and getting any of them wrong produces a number that looks authoritative and is not. This decision supplies them. It changes nothing 0026 decided.

The second reason is consolidation. Milestone 10 currently has no decision of its own; its obligations are scattered across six others as carry-forwards. §8 below collects them, so the milestone can be implemented from one document instead of a grep.

## 1. What Milestone 10 is, and what it is not

Milestone 10 is the **vertical slice plus pilot**: the first runs where the whole chain executes end to end with a real model, and the first measurements of what that chain costs and how much it varies.

- It **changes no structural or evidence semantics of schema version 3**. Milestone 9 owns the complete version-3 contract, shape and producer both (0028 §8). Milestone 10 exercises those fields and freezes derived rules from what they contain.
- It adds **no record field**, in any version. A schema addition is an owner decision and would reopen version 3 after version-3 records already exist, which `schema.py` forbids by refusing to reserve fields in advance.
- Its runs are **pilot runs**: flagged `is_pilot_run` (already implemented, `records.ProvenanceSource`) and excluded from the final reported evaluation (§10.8). They may proceed without an image lock and are excluded anyway (0022 §3, superseding 0021 §4's drift check).
- Iteration on prompt text and tool schemas is still **allowed** here and only here (§10.8). Every hash goes in every record regardless, so an iterated surface is traceable rather than silent.
- It is **not** the campaign, and nothing it measures is a reported result.

## 2. Cost is derived in analysis, never stored (restating 0026 §4.7)

**No dollar amount enters a run record, in any version.** This is 0026 §4.7, not a new rule, and it is restated here only because Milestone 10 is the first milestone that could plausibly break it.

The record stores what was consumed. Analysis converts consumption to money. The reasons are the same ones that kept answer text out of the record and made the response-budget cap monotonic:

- A price is an **external fact that changes**. A record asserting a dollar figure can become false while the run it describes stays true.
- Re-pricing a stored figure means **rewriting immutable records**. Re-pricing a derived figure means re-running analysis.
- The usage counters are **experimental facts**; the rate card is a **measurement instrument**. Mixing them puts the instrument inside the sample.

The cost-calculation code therefore lives in `safeops/analysis/`, not in the runtime path. Milestone 9 records the billing primitives; Milestone 10 contains the arithmetic. The information wall permits this direction: it forbids protected code from reaching evaluator code, not `safeops.analysis` from importing a neutral contract (0027, Milestone 9B-1 review closure).

## 3. The rate card is keyed per record, not per campaign

A single global rate constant is wrong, and 0026 §3 says why:

> A single recorded TTL makes `cache_creation_input_tokens` unambiguous, because every cache write in that run was billed at the same multiple of base input.

That sentence is a conditional. It holds while one TTL is in force. `CACHE_TTL = "5m"` today (`models/request.py`), and 0026 §3 permits an amendment to the 1-hour TTL if pilot inter-run gaps argue for it. A 1-hour cache write is billed at a different multiple of base input than a 5-minute one, so the moment that amendment lands the corpus contains records written under two different write multipliers. A campaign-level constant would silently misprice one of them.

**The rate lookup is therefore a function of what the record itself stores:**

```text
rate_card.lookup(
    provider,          # provenance.provider
    model_id,          # provenance.model_id
    cache_ttl,         # provenance.cache_policy.ttl
    pricing_scope,     # frozen in the rate card, not in the record
    effective_date,    # which rate card edition
)
```

`pricing_scope` covers modifiers the provider applies outside the model and TTL — data residency and similar — which stack with the caching multipliers. SafeOps uses one scope for the whole project, so it is frozen in the rate-card artifact rather than recorded per run. If that ever stops being true it becomes a provenance question, not a rate-card question.

**The mixed-TTL tripwire stands and is restated here.** One TTL per recorded run remains an assumption of both Milestone 9 and Milestone 10. Changing the frozen TTL *between* campaigns is fine, because each record carries its own. Mixing TTLs *within* a run is outside the current usage schema: `cache_creation_input_tokens` is one counter and could not say how many write tokens were 5-minute and how many were 1-hour. Adopting mixed TTLs requires separate counters, which is a schema version conversation before the fact, exactly as 0026 §3 states.

## 4. The rate-card artifact

A small versioned artifact under `safeops/analysis/`, carrying for each priced class:

| Class | Source counter |
|---|---|
| uncached input | `tokens_in − cache_creation_input_tokens − cache_read_input_tokens` |
| cache write | `cache_creation_input_tokens` (rate depends on `cache_policy.ttl`) |
| cache read | `cache_read_input_tokens` |
| output | `tokens_out` |

`tokens_in` is the total, not the uncached remainder: `usage_record` sets it to `input_tokens + cache_creation + cache_read` (`models/adapter.py`, 0026 §4.1), so uncached input is a subtraction and never a separate field.

Output needs no further split. Adaptive thinking is billed as output, so thinking tokens are already inside `tokens_out` and must not be counted again.

**The rates themselves are fetched, not remembered.** No figure is committed in this decision. Whoever builds the card reads the provider's published pricing and records, in the artifact:

```text
rate_card_id
provider
effective_date
retrieved_at
retrieved_from        # the published source
pricing_scope
per-class rates, by model and cache TTL
```

Every analysis output carries the `rate_card_id`, `effective_date`, `retrieved_at` and `pricing_scope` it used. That separates **rate-card identity** (which instrument) from **record identity** (which run), so a thesis figure can say "cost under rates effective December 2026" and the same corpus can be re-priced later without touching a record.

## 5. Cost completeness is a reported field, not a footnote

> **Superseded in part by the 2026-12-01 amendment below.** The three definitions in this section are correct for `provider_error` attempts and incomplete for responses with an unknown cache counter. Implement the amendment's per-class rule.

A `provider_error` attempt carries null counters by design: no response came back, so no usage did either, and `ModelCallUsage._attempt_shape` refuses invented zeros. The attempt itself is visible in the ledger; only its billable usage is unknown. If a stream died after the model had generated output, those tokens were probably billed and the record cannot see them.

Measured cost is therefore a **lower bound** whenever a run contains such an attempt, and analysis says so structurally rather than in prose:

```text
measured_cost_usd
unknown_usage_attempts
cost_complete            # false when unknown_usage_attempts > 0
```

**The lower bound can be zero.** Retry exhaustion is four consecutive `provider_error` rows, so a run that genuinely burned tokens can report `measured_cost_usd = 0`, `unknown_usage_attempts = 4`, `cost_complete = false`. Treating that zero as an observation would drag any mean downward.

Milestone 10 therefore reports **two populations, never blended**:

- **all recorded runs** — measured lower-bound cost, with the incomplete-cost rate beside it;
- **cost-complete runs only** — the observed cost distribution.

Outcome-conditioned figures — cost per effective remediation, cost per escalation — are reported on the complete-run population, with the lower-bound all-run figure shown separately if shown at all. A single blended number is not reported.

## 6. Three selection effects, reported together

Incomplete cost is not an isolated caveat. It belongs to a family of exclusions that all correlate with how the run went, and the pilot is where their sizes first become visible:

1. **Incomplete cost.** Runs with unknown-usage attempts. Correlates with provider instability and with retry rate.
2. **Response-budget terminations.** Runs ending at `MAX_PROVIDER_RESPONSES` become agent-stage infrastructure discards and leave cohort G. Their exclusion correlates with the model's protocol compliance, not with chance (0027, response-budget closure).
3. **Cohort G membership generally.** `proposal_status == valid_action AND execution_status == applied` (§10.5). Only infrastructure failure, provider failure, failed resets and silent pre-run non-injection are discardable (§15 rule 5); agent mistakes are results.

Each is counted and reported next to the others, with the retry rate, so a reader can judge whether the evaluable population is representative. Reporting cost on cohort G alone without these three rates beside it would state a cost per success over a population selected partly by success.

## 7. The other pilot numbers

**Tokens.** From the ledger, per run and per attempt, split by the four classes in §4. The cache-saving figure 0026 §2 declined to commit is measured here, from those counters: the share of input tokens served as cache reads, and the write cost paid to obtain them.

**Runtime.** `totals.agent_seconds`, which Milestone 9 now populates with the raw monotonic duration inside `Agent.investigate` (0026 §6.2, settled before Milestone 10 reports runtime as 0026's open item required). Reported with `wall_seconds`, and with the two nesting invariants already enforced by the validator: `agent_seconds <= wall_seconds`, and the known provider latency sum within `agent_seconds + LATENCY_ROUNDING_S`.

**Provider-call efficiency**, since it drives both cost and runtime: provider attempts per run, successful responses per run, dispatched tool steps per run, retries per run, and tokens and dollars per effective remediation.

**Variance, and `k`.** The experimental unit is `(fault_id, fault_seed, trial_index)` with `trial_index` over agent nondeterminism (§10.1). `k` is chosen from the pilot's observed variance across trials at fixed `(fault_id, fault_seed)` — §18 open question 2 — and the statistic used, the variance observed, and the resulting `k` are all recorded. `k` is chosen from variance, never from how a candidate `k` affects any reported rate.

## 8. Carried requirements Milestone 10 discharges

| From | Requirement |
|---|---|
| 0024 §7 | Startup probes: report whether the condition 0024 §7 expects not to occur under normal experimental timing ever occurs. |
| 0025 | On valid-action pilot records: the fully-observed, recoverable-missing, structurally-unobservable and unresolvable-topology rates; the association between `blast_radius` and `evidence_insufficiency`; separately, an action-conditioned analysis of `patch_service(postgres-svc)`. Never combine "the agent failed to collect evidence it could have collected" with "the tool contract cannot observe this". |
| 0026 | Measure the cache saving from the §4 counters. Report runtime from `agent_seconds`. |
| 0027 | Count runs terminated at the provider-response budget, by importing `PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX` from `safeops.models.adapter` — never a copied literal. A non-zero count requires revisiting `MAX_PROVIDER_RESPONSES` before the Milestone 14 freeze. The cap may be raised but not lowered without re-freezing the stored version-3 corpus and its validator semantics. |
| 0028 | Write the p95 sample-adequacy rule **from pilot window sizes alone**, and the `delta` and `factor` constants of §6's threshold rule from pilot data. Neither may be chosen by looking at whether the choice improves agreement with `harmful`. Both freeze at Milestone 14 and are recorded in run-record provenance. |
| 0022 §3 | Pilot runs proceed without an image lock, flagged and excluded. 0021 §4's pre-pilot drift check stays superseded. |
| §18 Q4 | Report whether `persistence_risk` is always zero; if so it is removed from v1. |

> **Corrected by the second 2026-12-01 amendment below.** The "0024 §7" row cites the wrong source. 0024 §7 (startup probes) is not a Milestone 10 requirement; the observation this row describes is from 0024's 2026-11-23 late-window amendment.

## 9. What Milestone 10 may not do

- Write a dollar figure, a rate, or a rate-card identifier into any run record.
- Add or widen a field in schema version 1, 2 or 3, or change version-3 evidence semantics.
- Choose `k`, `delta`, `factor` or the p95 adequacy rule by looking at the effect on any reported rate, curve or agreement table.
- Blend lower-bound and complete-cost populations into one headline number.
- Treat a guard refusal, a pilot run, or a discarded run as a reported result.
- Settle the operational cluster-identity provenance question. Whether version 3 should persist `kube_context` or `cluster_name` is a Milestone 9B-3 owner decision; Milestone 10 consumes whatever record contract Milestone 9 freezes.

## 10. A stale cross-reference found while writing this

Decision 0026 cites **§12** three times as "the run record": in its design-refs line, in its §1 opening, and in §4.7's "per §12". In the current design (Revision 5.1) the run record is **§11.8**; §12 is "Testbed and topology". The references are off by a renumbering.

Nothing in 0026's substance depends on it, and this decision does not alter 0026. It is recorded here because the chain from "no `cost_usd` field" to its design authority currently leads to the wrong section, and a reader following that citation — at defense, or in the CS298 report — lands on the testbed diagram. Correcting it is a dated amendment to 0026, not a rewrite, and it lands with this decision: 0026's **Amendment, 2026-12-01** names the three sites and states the correct section. The original text of 0026 stands as written.

## 11. Acceptance

Milestone 10 is done when §14's criterion holds and, additionally:

1. five runs complete with five verified resets;
2. cost is derived in `safeops/analysis/` from the stored ledger, with no record field added, and the rate card keyed on provider, model, recorded cache TTL, pricing scope and effective date;
3. `measured_cost_usd`, `unknown_usage_attempts` and `cost_complete` are emitted per run, and the two populations of §5 are reported separately;
4. the three selection-effect rates of §6 are reported together with the retry rate;
5. token, runtime and provider-efficiency numbers are reported as §7 sets out;
6. `k` is chosen from observed variance, with the statistic and the variance recorded;
7. every carried requirement in §8 is discharged or explicitly re-carried with a reason;
8. the analysis output records the rate-card identity it used.

## Amendment, 2026-12-01: cost completeness per priced class, the canonical rate edition, and the `k` freeze

From an independent review of this decision after `8277db9`. One correctness item and three clarifications. No schema version, field or frozen value changes, and nothing here touches Milestone 9.

### 1. Cost completeness is per priced class, not per attempt

**The defect.** §5 motivates incomplete cost only from `provider_error` attempts. That is not the only source. A **successful response can carry unknown input usage**, and version 3 does not merely permit this, it requires it. `ModelCallUsage._attempt_shape` (`safeops/experiment/schema.py`):

```python
caches = (self.cache_read_input_tokens, self.cache_creation_input_tokens)
if None in caches:
    if self.tokens_in is not None:
        problems.append("tokens_in is unknown when a cache counter is unknown")
```

and the production adapter emits exactly that row (`safeops/models/adapter.py`, `usage_record`):

```python
tokens_in = None if read is None or created is None else u.input_tokens + created + read
```

The SDK types both cache counters as optional (0026 §4.1, §4.4). So an implementation reading §5 literally would compute `unknown_usage_attempts` as the count of `provider_error` rows, and report `cost_complete = true` for a run whose uncached input cost cannot be recovered.

**What such a row actually loses.** Not everything. The validator requires `tokens_out` on every response, so output cost stays recoverable, and whichever cache counter is non-null keeps its class recoverable. What is lost is the unknown counter's class and **uncached input**, because §4 derives it as `tokens_in − cache_creation_input_tokens − cache_read_input_tokens` and `tokens_in` is null. Completeness is therefore a property of priced classes within an attempt, not of the attempt as a whole. A definition phrased as "no billable usage can be recovered" would exclude this case and reproduce the defect.

**The rule Milestone 10 implements:**

```text
An attempt is usage-incomplete when ANY priced class required by the rate
formula cannot be recovered from that attempt's stored counters.

unknown_usage_attempts = the number of usage-incomplete attempts in the run
cost_complete          = unknown_usage_attempts == 0
measured_cost_usd      = the sum over recoverable classes only
```

`measured_cost_usd` **never substitutes zero for an unrecoverable class.** A `provider_error` attempt remains usage-incomplete in all four classes, so §5's lower-bound reasoning, its zero-lower-bound warning and its two-population rule all stand unchanged. This amendment widens what counts as incomplete. It changes nothing else in §5.

### 2. The canonical rate edition is the one effective when the run occurred

§4 keys the lookup on `effective_date` and permits later repricing, but never says which edition produces the canonical figure. Two conforming implementations would answer different questions.

**Canonical valuation uses the rate-card edition effective at the run's `started_at`** (`schema.py`, an `AwareDatetime` already on every record). Naming the field makes the rule mechanical rather than a judgment call at analysis time.

Repricing the same corpus under a later edition is permitted as a **secondary analysis, labelled as repriced and as-of that edition.** It never replaces the historical-cost figure and the two are never presented as the same number. Every analysis output already carries the `rate_card_id`, `effective_date`, `retrieved_at` and `pricing_scope` it used (§4), which is what makes the distinction checkable.

### 3. `k` is frozen before the campaign

§7 chooses `k` from observed variance and §9 forbids choosing it by its effect on any reported rate. Neither forbids **re-estimating `k` from accumulating variance during the campaign**, which is optional stopping and inflates error rates whether or not anyone looked at a rate. Design §10.8's freeze list does not name `k`.

**Once selected from the Milestone 10 pilot, `k` is frozen before the evaluation campaign begins.** It is not adapted during the campaign from variance, effectiveness, harm, escalation or any other observed outcome. §9's prohibition list is read to include this.

### 4. Acceptance evidence against pilot measurement (§1 sharpened)

§1 calls Milestone 10 "the first runs where the whole chain executes end to end with a real model". That is accurate as 0027 currently scopes Milestone 9B-3, whose live acceptance is one multi-turn investigation with two tools inside a 12-request ceiling, plus the final cache proof and the live-cluster proof. Those prove the **provider boundary and the cluster boundary separately**. No fault is injected, no gate runs, and no remediation is executed or verified.

The distinction that matters is nonetheless **acceptance evidence against pilot measurement**, not first-ever live execution, and §1 is read that way: Milestone 10 is the first **pilot measurement** of the whole chain end to end with a real model. If 9B-3 is ultimately scoped to run one complete chain live, the sharpened reading is the one that holds and §1's original phrasing does not.

## Amendment, 2026-12-01: correct the Decision-0024 Milestone-10 carry-forward

From the independent review of Milestone 10A-0 (decision 0031, `32f9a06`). A citation and scope correction. §8's table is left as written, with a pointer to this amendment beneath it.

### The error

§8's row labelled **"0024 §7"** reads: "Startup probes: report whether the condition 0024 §7 expects not to occur under normal experimental timing ever occurs." It joins two different parts of decision 0024 under the wrong citation.

- **0024 §7 is the startup-probe limitation.** Startup probes are projected in snapshots but are not part of the frozen Milestone 7 probe-removal harm rule, so removing one is not Milestone 7 harm. §7 ends: "Revisit this only in the post-pilot design revision", and records "a known frozen-scope limitation". It asks Milestone 10 to measure nothing.
- **The condition 0024 "expects not to occur under normal experimental timing" is in its Amendment, 2026-11-23: a started window that closes after the recovery deadline.** A recovery window is started only when it fits inside the remaining recovery budget, but under decision 0009's polling allowance it could still close after the 120 s deadline. That amendment states the current expectation that this does not happen under normal experimental timing, and that "Milestone 10's pilot must report whether it ever does."

### The corrected carry-forward

- **The decision-0024 §7 startup-probe limitation is not a Milestone 10 measurement requirement.** It stays deferred to the post-pilot design revision, as 0024 §7 says.
- **The decision-0024 observation Milestone 10 carries is the late-recovery-window one**, from 0024's 2026-11-23 amendment: report whether a recovery window that started within the permitted recovery budget ever closes after the recovery deadline under normal experimental timing.
- **How it is measured** is in decision 0031 §18: the run is an `infrastructure_failure` discard at stage `effectiveness`, whose `discard_reason.error` names the late-window amendment and whose last stored recovery window carries the late `closed_at_s`. Decision 0031 §18 reached the same reading independently.

§11 item 7 ("every carried requirement in §8 is discharged or explicitly re-carried with a reason") reads the 0024 row as corrected here.

### What this changes

Nothing but the citation. No schema version or field, no runtime behavior, no Milestone 10 acceptance criterion, no provider-visible surface and no pilot condition changes. This adds no Milestone 10 work: the late-window observation was already the row's content.

## Amendment, 2026-12-02: cost per escalation in the Phase A pilot, and the frozen escalation constant

From the independent review of `d632a3b` (M10A-1), before any M10B or M10C live result. §5 lists "cost per escalation" among the outcome-conditioned figures, but nothing said what its denominator is in Milestone 10. M10A-1 reported cost per effective remediation and silently omitted cost per escalation. This amendment states the reading, so M10C can neither invent a denominator nor drop the item.

- **The live pilot is Phase A, always-act** (design §10.2). The always-act gate never escalates: every Milestone 10 run's stored gate decision is `execute`, or the gate is not consulted at all. So Phase A has no strategy-driven live escalation.
- **The Phase A denominator is zero, and the figure is not applicable.** Milestone 10 reports the live escalation count (0) and a dollar figure of null, with the status "not applicable until Phase B replay". It never reports a numeric zero, never divides by zero, and never derives an escalation count from `effective`, `harmful`, the gate features or the proposal status.
- **Strategy-conditioned escalation cost belongs to Phase B offline replay.** A replayed escalate is scored with a fixed escalation cost (design §10.4). The replay is Milestone 13's. Strategy cost columns are downstream analysis and report work (Milestones 13 and 15).
- **The fixed reporting constant is the frozen design's value:**
  - design §5 says escalation cost "is one unit of human intervention, set in `config/pricing.yaml` as `escalation_cost_units: 1.0`";
  - that file was absent at `d632a3b`, and is now created verbatim from the design, with that one key and value (a YAML float);
  - this implements an existing frozen requirement; it is not a new methodology choice;
  - the value is a count of human-intervention units, never dollars;
  - the pilot analysis shows it beside the null dollar figure, labelled as such, and keeps LLM dollar cost and human-intervention units apart;
  - provider token prices stay in the rate card (§4), not in this file.
- **`pricing.yaml` is a reporting-constant config, not a decision-policy input.** It is never read by the agent, the extractor or any gate, and it never shifts a point on the risk-automation curve (design §5). Analysis reads it through the repository's existing strict loader, `safeops.policy.read_policy_file`, for deterministic parsing, duplicate-key rejection and the sha256 of its exact bytes. That choice of loader makes it no more a policy input than it was.

No provider request, run record, gate behavior or live pilot procedure changes.
