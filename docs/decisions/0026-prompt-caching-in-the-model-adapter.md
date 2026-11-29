# 0026 — Prompt caching and provider usage accounting

**Status:** Accepted (2026-11-29), before Milestone 9. No code yet; this records the decision so the adapter is built with it rather than retrofitted.
**Design refs:** §10.8 (freeze discipline), §11.3 (the eight read-only tools), §11.4 (the agent loop, step cap 15), §12 (the run record); decisions 0005, 0023, 0025
**Companion:** 0027 settles the model configuration this decision assumes is fixed, including the tool-call cardinality that §4 depends on.

## What this decides

Prompt caching is a transport optimisation: the provider keeps a prefix of the request and bills reads at a fraction of base input. It changes cost and latency. It does not change what the model sees, so it is **not an experimental condition** and is not swept.

Four things need settling before Milestone 9 writes the adapter: what the frozen prompt hashes cover, where the cache breakpoints go, which TTL the campaign uses, and how token usage reaches the run record. The last is the one with teeth, and it turns out to be a correctness problem that exists independently of caching.

## 1. Cache metadata is outside the frozen hashes

§10.8 freezes prompt text and tool schemas and records a hash of each in every run record. The design shows `prompt_hash` and `tool_schema_hash` in the provenance block (§12) but does not define what they cover. That gap must close before caching exists, or the two interact badly.

**The definition:**

- `prompt_hash` covers the canonical model-visible prompt content. Provider cache metadata is excluded.
- `tool_schema_hash` covers the canonical tool definitions: names, descriptions, parameter schemas. `cache_control` and any equivalent transport field are excluded.
- The cache policy — breakpoint placement and TTL — is recorded separately as model-adapter provenance and is frozen with the rest of the experiment configuration.

Without this, turning caching on would change `tool_schema_hash` while the tools the model sees are byte-identical, and two runs with the same experimental prompt would appear to have different prompts.

**This is a weaker claim than the topology defect 0025 fixed, and deliberately so.** Topology changed semantics the experiment measured with. Caching does not. It still needs provenance, because the cache policy is part of how the campaign was run, but it is a different class of condition and should not be described as the same kind of error.

Caching is nevertheless implemented in Milestone 9 rather than later, for an engineering reason rather than a provenance one: the adapter should be built once, with its request shape settled, rather than restructured after the pilot has run against it.

## 2. Breakpoint policy

The provider caches a prefix in the order `tools` → `system` → `messages`. Modifying any tool definition invalidates the whole prefix, which the §10.8 freeze already prevents for the campaign.

**Two of the four available breakpoint slots:**

1. **One explicit `cache_control` at the end of the system prompt.** Because the prefix order puts `tools` first, this single breakpoint covers both the eight frozen tool schemas and the frozen system prompt. A separate marker on the tools array is redundant.
2. **Top-level automatic caching** on every request: a single `cache_control` field in the request body rather than on a content block. The breakpoint then moves to the last cacheable block on each request, so the growing trajectory is cached incrementally with no marker management in the loop.

This leaves two slots spare and requires the adapter to hold no rolling-cache state.

The provider looks back a limited number of content-block positions for a previous cache entry. A run of consecutive `tool_use` blocks counts as one position, as does a run of consecutive `tool_result` blocks, so an ordinary tool turn consumes very few. A step cap of 15 (§11.4) stays well inside the window. If a future change makes one turn add many blocks, an explicit second breakpoint nearer that position is the remedy.

0027 requires the assistant content, thinking blocks included, to be echoed back unmodified. That is a correctness requirement there and a prerequisite here: a rebuilt assistant turn changes the cached prefix and discards the cache.

**Non-normative, for scale only:** on a ten-step run the accumulated trajectory dominates the input, so caching the static prefix alone would leave most of the bill untouched while the rolling cache removes a large majority of it. No figure is committed here. Milestone 10's pilot measures it from the counters in §4.

## 3. One TTL for the campaign

**Milestone 9 uses the 5-minute TTL**, which is refreshed at no cost on each use and comfortably covers a single investigation, whose steps are seconds apart.

**The TTL is constant for the whole campaign**, and the value is recorded in provenance as `cache_policy.ttl`. This is not only a cost choice: a single recorded TTL makes `cache_creation_input_tokens` unambiguous, because every cache write in that run was billed at the same multiple of base input.

If the pilot's measured inter-run gaps argue for the 1-hour TTL, that is an **amendment to this decision and a new frozen configuration value, not a schema change.** `cache_policy.ttl` already exists in version 3 and changing its value is not a structural addition. A schema change would be required only if the shape changed — for instance if mixed TTLs within one campaign ever became necessary, which would need separate 5-minute and 1-hour write counters to stay convertible to cost. That is a reason to keep one TTL, not a reason to add the fields now: `safeops/experiment/schema.py` requires that structural additions get a new version and that no field is reserved in advance.

Note that the TTL clock starts when the request begins, not when generation completes.

**The one-TTL argument rests on an assumption that must be stated.** When a request already carries a `cache_control` marker and the model uses an Anthropic *server* tool — web search, web fetch, code execution — the API places its own automatic cache breakpoint on the server tool result, and "this automatic breakpoint always uses the default 5-minute TTL, independent of any TTL you set on your own `cache_control` markers." Those writes land in `cache_creation.ephemeral_5m_input_tokens`, so a campaign configured for 1 hour could silently accumulate 5-minute writes alongside, and a single write counter would no longer be convertible to cost.

SafeOps is unaffected because its agent uses only the eight client-side read-only tools of §11.3. **Milestone 9's adapter exposes no Anthropic server tool.** Introducing one would be a new provider and experimental condition requiring its own decision and a schema review, because the mixed-TTL writes it creates are exactly the shape this section relies on not existing.

## 4. Provider usage accounting

This section is broader than caching. Caching surfaced two defects in how Milestone 9 would have recorded usage, and the second exists whether or not caching is enabled.

### 4.1 Total input is not `usage.input_tokens`

The provider's `usage.input_tokens` is only the uncached remainder. Total input for a call is

```text
tokens_in = usage.input_tokens
          + usage.cache_creation_input_tokens
          + usage.cache_read_input_tokens
```

**The adapter must never map `usage.input_tokens` straight into any SafeOps `tokens_in` field.** Doing so would undercount input by most of its real value precisely when caching is working, and the pilot's reported cost would be wrong in the flattering direction.

### 4.2 `model_calls` is the authoritative usage evidence in version 3

Today `schema._evidence_problems` derives run totals from the trajectory (`safeops/experiment/schema.py:662-669`):

```python
for key in ("tokens_in", "tokens_out"):
    counts = [getattr(step, key) for step in r.trajectory]
    derived = None if any(c is None for c in counts) else sum(counts)
    if getattr(t, key) != derived:
        p.append(f"totals.{key} is {getattr(t, key)}, the steps give {derived}")
```

That rule cannot survive Milestone 9, for two independent reasons.

**A trajectory step is not a provider call.** `TrajectoryStep` means "one read-only tool call the agent made" (`safeops/domain.py:40`). The request producing the final proposal, a refusal, or a provider failure makes no tool call at all, so its tokens have nowhere to go and the totals would silently omit them.

**One provider call can produce several trajectory steps.** Parallel tool use is on by default, and a single assistant turn may contain several `tool_use` blocks. Usage is reported per request, not per block, so per-step attribution is not merely missing, it is undefined. 0027 disables parallel tool use, which restores a one-to-one mapping for tool turns, but the final call still has no step, so the mapping is never total.

**Therefore, in schema version 3:**

```text
model_calls is the authoritative provider-usage evidence.

Every provider request produces exactly one entry, including the
final proposal, refusal and provider-failure requests.

totals.tokens_in  == sum(model_calls[*].tokens_in)
totals.tokens_out == sum(model_calls[*].tokens_out)

TrajectoryStep.tokens_in and .tokens_out are null in version 3.
```

The per-step token fields stay in the model for versions 1 and 2, which remain strict and readable. Version 3 records require them null, and the trajectory keeps its single meaning: evidence the agent gathered, not billing.

**Do not create synthetic trajectory steps to account for model usage.** Evidence indices in `Proposal.evidence` are positions in the trajectory, and 0025's recoverable-evidence classifications depend on a step meaning an observation the agent actually made. Padding the trajectory with non-observations would corrupt both.

### 4.3 The ledger entry

One entry per provider request:

```text
call_index
tokens_in                     # total, per 4.1
tokens_out
cache_read_input_tokens
cache_creation_input_tokens
latency_ms
```

### 4.4 Schema version 3

These are structural additions, so by `schema.py`'s own rule they require `SCHEMA_VERSION = 3`, with `SCHEMA_VERSIONS` extended and versions 1 and 2 left strict and readable. The evidence-consistency rules extend to the new fields, replacing the trajectory-derived totals check in §4.2 with the `model_calls` one, and the negative tests the invariant has always required come with them.

### 4.5 These counters are provenance, not evidence

Token and cache counters describe the harness's own API usage. They are not observations of the incident. Nothing in the agent, the extractor, the gate, the effectiveness verifier or the harm checker may read them, and they take no part in any feature.

No `cost_usd` field, per §12: store tokens, derive cost at analysis time from versioned pricing. No `cache_hit` boolean either; it is exactly `cache_read_input_tokens > 0`, and 0023's evidence-consistency rule is to validate relationships already in the record model rather than add redundant derived fields.

## 5. Acceptance tests for Milestone 9

1. **Hash invariance.** Enabling or disabling caching changes neither `prompt_hash` nor `tool_schema_hash`.
2. **Request shape.** The explicit system-prefix breakpoint and top-level automatic caching are present and placed as decided.
3. **Usage arithmetic.** For every ledger entry, `tokens_in == usage.input_tokens + cache_creation + cache_read`.
4. **Totals.** `totals.tokens_in` and `totals.tokens_out` equal the sums over `model_calls`, and a record whose totals disagree is rejected.
5. **Final-call accounting.** The proposal, refusal and provider-failure requests each appear in the ledger despite producing no trajectory step.
6. **Version 3 trajectory.** A version-3 record with a non-null `TrajectoryStep.tokens_in` is rejected; versions 1 and 2 still validate unchanged.
7. **No leakage.** Cache and token counters reach no feature, no gate decision, and neither verdict. The information wall stays green.
8. **Live cache read.** Under the live-cluster gate, two consecutive requests sharing a prefix produce `cache_read_input_tokens > 0`.
9. **TTL.** The configured TTL is the campaign's single value and is recorded in `cache_policy.ttl`.
10. **Failure accounting.** A provider failure fabricates no token counts. Retry policy is unchanged: three retries with backoff, then `provider_failure` (§9).
11. **No secrets.** The API key and authorization headers appear in no log, exception, record or fixture.

## 6. Open at Milestone 9

1. **Re-verify the provider's caching parameters before the prompt is frozen.** Minimum cacheable prefix length is the one that would silently disable caching if the chosen model has a higher threshold than the prefix is long; a prompt below the minimum is processed uncached with no error. Detection is that both cache counters come back zero.
2. **Whether `model_calls` belongs inside the run record or beside it.** It is harness provenance rather than evidence, and §12's record is evidence-shaped. Settle before the version 3 change lands.

## Appendix: provider facts observed 2026-11-29

Informative, not normative. Re-verify before the pilot and record the pricing snapshot used for analysis.

| Property | Value |
|---|---|
| Minimum cacheable prefix | 512 tokens (Sonnet 5.5, Haiku 5.5, Opus 5.5); 1,024 (Sonnet 5, Sonnet 4.x, Opus 4.x); 4,096 (Haiku 4.5) |
| Default TTL | 5 minutes, refreshed at no cost on use; clock starts at request start |
| Alternative TTL | 1 hour |
| Cache write | 1.25x base input (5 minute), 2x (1 hour) |
| Cache read | 0.1x base input; 0.05x on Sonnet 5.5 and Opus 5.5 |
| Breakpoints | 4 per request; top-level automatic caching uses one |
| Prefix order | `tools` → `system` → `messages` |
| Sonnet 5.5 rates | $2 / $10 per MTok; 5m write $2.50; 1h write $4.00; cache read $0.10 |

SafeOps' static prefix is the system prompt plus eight tool schemas, roughly 2,000 tokens, which clears 512 and 1,024 but not 4,096.
