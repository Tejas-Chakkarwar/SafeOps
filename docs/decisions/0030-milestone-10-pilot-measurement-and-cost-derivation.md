# 0030 — Milestone 10: what the pilot measures, and how LLM cost is derived without entering the record

**Status:** Accepted (2026-12-01), before Milestone 10. Settles how the pilot's cost number is computed, what else the pilot must report, and which carried requirements Milestone 10 discharges. Adds no field to any schema version.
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
