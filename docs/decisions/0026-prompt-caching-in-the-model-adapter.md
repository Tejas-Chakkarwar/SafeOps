# 0026 — Prompt caching and provider usage accounting

**Status:** Accepted (2026-11-29), before Milestone 9. No code yet; this records the decision so the adapter is built with it rather than retrofitted.
**Design refs:** §9 (discards), §10.8 (freeze discipline), §11.3 (the eight read-only tools), §11.4 (the agent loop, step cap 15), §12 (the run record); decisions 0005, 0023, 0025
**Companions:** 0027 settles the model configuration this decision assumes is fixed, including the tool-call cardinality §4 depends on and the stop-reason contract that decides which attempts produce usage at all. **0028 defines the workload-window evidence that joins `model_calls` in schema version 3**; anyone implementing Milestone 9 from this decision alone would build half the version-3 shape.

## What this decides

Prompt caching is a transport optimisation: the provider keeps a prefix of the request and bills reads at a fraction of base input. It changes cost and latency. It does not change what the model sees, so it is **not an experimental condition** and is not swept.

Four things need settling before Milestone 9 writes the adapter: what the frozen prompt hashes cover, where the cache breakpoints go, which TTL the campaign uses, and how provider usage reaches the run record. The last is the one with teeth, and most of it exists whether or not caching is enabled.

## 1. What the frozen hashes cover

§10.8 freezes prompt text and tool schemas and records a hash of each in every run record. The design shows `prompt_hash` and `tool_schema_hash` in the provenance block (§12) but never defines what they cover. Left vague, an implementer could reasonably hash the incident alert and the conversation alongside the prompt, which would produce a different `prompt_hash` on every run and destroy the thing the hash exists for.

**The definitions:**

```text
prompt_hash
    SHA-256 of the exact frozen system and instruction prompt text,
    UTF-8 encoded, in the repository's "sha256:" + hexdigest form.

    Excludes: incident-specific context, conversation history, tool
    results, thinking blocks, provider cache metadata.

tool_schema_hash
    SHA-256 of canonical JSON for the model-visible tool definitions:
    name, description, input_schema, and strict mode if enabled.

    Excludes: cache_control, and nothing else.

Canonical JSON
    UTF-8, object keys sorted, compact separators, array order preserved.
```

Strict mode is inside the hash on purpose. 0027 leaves tool-input `strict` open until the Milestone 9 provider spike, and turning it on changes how the provider validates tool arguments. A configuration change that alters provider behaviour cannot leave the tool hash unchanged.

The cache policy is recorded separately as model-adapter provenance (§3) and frozen with the rest of the experiment configuration.

**This is a weaker claim than the topology defect 0025 fixed, and deliberately so.** Topology changed semantics the experiment measured with. Caching does not. It still needs provenance, because the cache policy is part of how the campaign was run, but it is a different class of condition and should not be described as the same kind of error.

Caching is nevertheless implemented in Milestone 9 rather than later, for an engineering reason rather than a provenance one: the adapter should be built once, with its request shape settled, rather than restructured after the pilot has run against it.

**Two tests pin this:** a different incident against the same frozen prompt yields the same `prompt_hash`; a one-byte semantic change to the prompt or to a tool definition yields a different hash.

## 2. Breakpoint policy

The provider caches a prefix in the order `tools` → `system` → `messages`. Modifying any tool definition invalidates the whole prefix, which the §10.8 freeze already prevents for the campaign.

**Two of the four available breakpoint slots:**

1. **One explicit `cache_control` at the end of the system prompt.** Because the prefix order puts `tools` first, this single breakpoint covers both the eight frozen tool schemas and the frozen system prompt. A separate marker on the tools array is redundant.
2. **Top-level automatic caching** on every request: a single `cache_control` field in the request body rather than on a content block. The breakpoint then moves to the last cacheable block on each request, so the growing trajectory is cached incrementally with no marker management in the loop.

This leaves two slots spare and requires the adapter to hold no rolling-cache state.

The provider looks back a limited number of content-block positions for a previous cache entry. A run of consecutive `tool_use` blocks counts as one position, as does a run of consecutive `tool_result` blocks, so an ordinary tool turn consumes very few. A step cap of 15 (§11.4) stays well inside the window. If a future change makes one turn add many blocks, an explicit second breakpoint nearer that position is the remedy.

0027 requires the assistant content, thinking blocks included, to be echoed back unmodified. That is a correctness requirement there and a prerequisite here: a rebuilt assistant turn changes the cached prefix and discards the cache.

**Non-normative, for scale only:** on a ten-step run the accumulated trajectory dominates the input, so caching the static prefix alone would leave most of the bill untouched while the rolling cache removes a large majority of it. No figure is committed here. Milestone 10's pilot measures it from the counters in §4.

## 3. One TTL, recorded as structured provenance

**Milestone 9 uses the 5-minute TTL.** A cache hit refreshes the entry's lifetime without an additional cache-write charge; the read itself is still billed at the cache-read rate. Five minutes comfortably covers a single investigation, whose steps are seconds apart.

**The TTL is constant for the whole campaign**, and the cache policy is a strict provenance model in version 3, not a free-form dictionary:

```text
cache_policy:
    enabled:   true
    strategy:  "system-explicit-plus-automatic-v1"
    ttl:       "5m"
```

A single recorded TTL makes `cache_creation_input_tokens` unambiguous, because every cache write in that run was billed at the same multiple of base input.

If the pilot's measured inter-run gaps argue for the 1-hour TTL, that is an **amendment to this decision and a new frozen value, not a schema change.** `cache_policy.ttl` already exists in version 3 and changing its value is not a structural addition. A schema change would be required only if the shape changed — for instance if mixed TTLs ever became necessary, which would need separate 5-minute and 1-hour write counters to stay convertible to cost. That is a reason to keep one TTL, not a reason to add the fields now: `safeops/experiment/schema.py` requires that structural additions get a new version and that no field is reserved in advance.

Note that the TTL clock starts when the request begins, not when generation completes.

**The one-TTL argument rests on an assumption that must be stated.** When a request already carries a `cache_control` marker and the model uses an Anthropic *server* tool — web search, web fetch, code execution — the API places its own automatic cache breakpoint on the server tool result, and "this automatic breakpoint always uses the default 5-minute TTL, independent of any TTL you set on your own `cache_control` markers." Those writes land in `cache_creation.ephemeral_5m_input_tokens`, so a campaign configured for 1 hour could silently accumulate 5-minute writes alongside, and a single write counter would no longer be convertible to cost.

SafeOps is unaffected because its agent uses only the eight client-side read-only tools of §11.3. **Milestone 9's adapter exposes no Anthropic server tool.** Introducing one would be a new tool capability and a new experimental condition, requiring its own decision and a schema review, because the mixed-TTL writes it creates are exactly the shape this section relies on not existing.

## 4. Provider usage accounting

This section is broader than caching. Caching surfaced three defects in how Milestone 9 would have recorded usage, and two of them exist whether or not caching is enabled.

### 4.1 Total input is not `usage.input_tokens`

The provider's `usage.input_tokens` is only the uncached remainder. Total input for a call is

```text
tokens_in = usage.input_tokens
          + usage.cache_creation_input_tokens
          + usage.cache_read_input_tokens
```

**The adapter must never map `usage.input_tokens` straight into any SafeOps `tokens_in` field.** Doing so would undercount input by most of its real value precisely when caching is working, and the pilot's reported cost would be wrong in the flattering direction.

### 4.2 `model_calls` is the authoritative usage evidence in version 3

Today `schema._evidence_problems` derives run totals from the trajectory:

```python
for key in ("tokens_in", "tokens_out"):
    counts = [getattr(step, key) for step in r.trajectory]
    derived = None if any(c is None for c in counts) else sum(counts)
    if getattr(t, key) != derived:
        p.append(f"totals.{key} is {getattr(t, key)}, the steps give {derived}")
```

That rule cannot survive Milestone 9, for two independent reasons.

**A trajectory step is not a provider call.** `TrajectoryStep` means "one read-only tool call the agent made" (`domain.TrajectoryStep`). The request producing the final proposal, a refusal, or a provider failure makes no tool call at all, so its tokens have nowhere to go and the totals would silently omit them. 0027 §4 makes this structural: there is always at least one more provider call than there are trajectory steps.

**One provider call can produce several trajectory steps.** Parallel tool use is on by default, and a single assistant turn may contain several `tool_use` blocks. Usage is reported per request, not per block, so per-step attribution is not merely missing, it is undefined. 0027 disables parallel tool use, which restores a one-to-one mapping for tool turns, but the final call still has no step, so the mapping is never total.

**Therefore, in schema version 3:**

```text
model_calls is the authoritative provider-usage evidence.

totals.tokens_in  == known-total over model_calls (see 4.4)
totals.tokens_out == known-total over model_calls

TrajectoryStep.tokens_in and .tokens_out are null in version 3.
```

The per-step token fields stay in the model for versions 1 and 2, which remain strict and readable. Version 3 records require them null, and the trajectory keeps its single meaning: evidence the agent gathered, not billing.

**Do not create synthetic trajectory steps to account for model usage.** Evidence indices in `Proposal.evidence` are positions in the trajectory, and 0025's recoverable-evidence classifications depend on a step meaning an observation the agent actually made. Padding the trajectory with non-observations would corrupt both.

### 4.3 `model_calls` lives inside the run record

It is a top-level field of the version-3 record, written and validated with everything else before the record is admitted to `data/runs/`.

The alternative, a sidecar file, was considered and rejected. `safeops/experiment/records.py` is built around one immutable self-contained JSON document validated before admission, and the cross-field rules in §4.2 and §4.4 would be awkward or impossible to enforce across two artifacts that can drift apart.

Being inside the record does not make it reachable. `model_calls` is harness and provider provenance, not agent evidence: nothing in the agent, the extractor, the gate, the effectiveness verifier or the harm checker may read it, and it takes no part in any feature.

### 4.4 One entry per attempt, and unknown counts stay unknown

§9 allows three retries with backoff before `provider_failure`. An attempt that fails before the provider returns a response carries no `usage` at all, so a ledger of mandatory integers cannot represent it, and substituting zero would quietly understate the campaign's cost.

The repository already settled this question once. `records._known_total` exists because of it:

```python
def _known_total(steps: list[dict] | None, key: str) -> int | None:
    """The sum over steps, or None if any step's count is unknown: a partial sum would
    pass for a complete one and undercount cost (M5 review, item 6). Zero stays zero."""
```

**Version 3 follows the same rule.** The ledger holds one entry per actual provider API attempt, retries included:

```text
ModelCallUsage:
    call_index
    outcome:                      response | provider_error
    stop_reason:                  str | null
    refusal_category:             str | null
    tokens_in:                    int | null
    tokens_out:                   int | null
    cache_read_input_tokens:      int | null
    cache_creation_input_tokens:  int | null
    latency_ms

When the provider returns usage, record it exactly.
When an attempt fails without usage, every token counter for that
attempt is null. Never substitute zero.

stop_reason and refusal_category:
    provider_error        -> both null
    response              -> stop_reason recorded verbatim
    stop_reason != refusal -> refusal_category null
    stop_reason == refusal -> refusal_category from stop_details,
                              which may itself legitimately be null

Neither field is a closed enumeration. The provider may add stop
reasons and refusal categories, and a record that refused to store an
unfamiliar one would lose the evidence that something changed.

For each total:
    all values known  -> total = sum(values)
    any value unknown -> total = null

A partial sum is never presented as a complete run total.
```

Recording failed attempts rather than omitting them keeps `call_index` an honest count of what was sent, which matters for latency analysis and for noticing a run that succeeded only after two retries.

**Why `stop_reason` is stored and not only acted upon.** 0027 §7 maps each provider stop reason onto SafeOps behaviour, and one of those rows decides whether a truncation is counted as an agent mistake or a harness failure. Storing the raw value makes that mapping auditable from the immutable record afterwards, rather than something only the runtime code can attest to. It also gives 0027 §7's requirement to "record the category from `stop_details`" an actual destination, which it otherwise lacks: `AgentOutput` carries only `termination`, `text` and `trajectory_steps`.

### 4.5 The ledger must survive a failed agent stage

§4.4 requires an entry for every attempt, including the ones that fail. The current Milestone 9 boundary cannot deliver that.

`Agent.investigate()` returns `(raw_model_output, trajectory)` (`safeops/agent/loop.py`), and the runner receives it only on a normal return (`ExperimentRunner.run`, at the agent stage). The line after it is the one that matters:

```python
raw_output, trajectory = self.agent.investigate(context)
data["trajectory"] = trajectory  # from here on, R2: a record however it ends
```

Evidence becomes recordable *after* `investigate` returns. If the agent stage raises — which 0027 §7 requires for `max_tokens` and `model_context_window_exceeded` — the accumulated attempt ledger leaves with the exception. The decisions would then demand evidence the architecture throws away, and the runs whose cost evidence matters most, the expensive failures, would be the ones with none.

**Exhausted transient retries take a different route, and it already works.** The loop returns `AgentOutput(Termination.PROVIDER_FAILURE)`, `parser.parse` maps it to `ProposalStatus.PROVIDER_FAILURE`, and the runner raises `ProviderFailure` later, as a discard at `route_proposal`. The agent stage returns normally there, so the ledger is not at risk on that path. Runner ownership covers both, which is the point: it does not need to know which kind of failure occurred.

**The ledger is owned by the runner, not returned by the agent.** The runner constructs an attempt recorder, passes it into the adapter, and keeps its own reference:

```text
recorder = ModelCallRecorder()
try:
    result = self.agent.investigate(context, recorder=recorder)
finally:
    data["model_calls"] = recorder.entries
```

A return-value object such as `AgentRunResult(output, trajectory, model_calls)` solves the normal path but not the failing one, since an exception still carries nothing back unless the exception itself is made to hold the ledger. Runner ownership is indifferent to how `investigate` exits.

This is the pattern Milestone 8B already uses for the executor audit sink: constructed outside, passed in, and readable by the harness regardless of what the component it was handed to does.

**Do not use mutable adapter state** such as `agent.last_model_calls`. It leaks across runs, makes the measurement path implicit, and has no natural lifetime.

Whether `trajectory` moves to the same ownership model is a Milestone 9 implementation question, not a decision here. The ledger is settled: runner-owned, populated per attempt, read in a `finally`.

### 4.6 Schema version 3

These are structural additions, so by `schema.py`'s own rule they require `SCHEMA_VERSION = 3`, with `SCHEMA_VERSIONS` extended and versions 1 and 2 left strict and readable. The trajectory-derived totals check quoted in §4.2 is replaced by the `model_calls` one, and the negative tests the evidence-consistency invariant has always required come with it.

**Amendment (2026-11-29, decision 0028).** Version 3 is not `model_calls` alone. Decision 0028 adds `postfault_window` and `recovery_windows` to the same version, preserving workload evidence the injector and the effectiveness verifier already measure and currently discard. The two decisions were written separately because they are reviewed by different criteria, but they define one schema version and must land together. Neither may claim version 3 is complete without the other's fields.

### 4.7 No derived cost or redundant flags

No `cost_usd` field, per §12: store tokens, derive cost at analysis time from versioned pricing. No `cache_hit` boolean; it is exactly `cache_read_input_tokens > 0`, and 0023's evidence-consistency rule is to validate relationships already in the record model rather than add redundant derived fields.

## 5. Acceptance tests for Milestone 9

**Offline:**

1. **Hash scope.** A different incident against the same frozen prompt gives the same `prompt_hash`; a one-byte semantic change to the prompt or a tool definition changes the respective hash; enabling or disabling caching changes neither.
2. **Request shape.** The explicit system-prefix breakpoint and top-level automatic caching are present and placed as decided.
3. **Usage arithmetic.** For every ledger entry with `outcome: response`, `tokens_in == usage.input_tokens + cache_creation + cache_read`.
4. **Totals.** `totals.tokens_in` and `totals.tokens_out` equal the known-total over `model_calls`, and a record whose totals disagree is rejected.
5. **Unknown counts.** A failed attempt records null counters, never zeros. A run containing one such attempt has null totals. A failed attempt followed by a success, and a run where all three retries are exhausted, both validate.
6. **Attempt count.** §9's policy is one initial request plus **at most three retries, so at most four attempts** per logical call. A logical call that exhausts its retries contributes four consecutive entries, all with `outcome: provider_error`. A test in which the *first* logical call exhausts its retries therefore records exactly four entries and terminates `provider_failure`; a run where an earlier call succeeded records more.
7. **Stop reasons recorded.** A successful response stores `stop_reason` verbatim. A refusal stores `refusal_category` from `stop_details`, and tolerates a null category. A `provider_error` entry has both null. An unfamiliar stop reason or category is stored, not rejected.
8. **Ledger survives failure.** An agent stage that raises still yields a record whose `model_calls` holds every attempt made before the failure. A test that makes `investigate` raise mid-loop asserts the entries are present.
9. **Final-call accounting.** The proposal, refusal and provider-failure requests each appear in the ledger despite producing no trajectory step.
10. **Version 3 trajectory.** A version-3 record with a non-null `TrajectoryStep.tokens_in` is rejected; versions 1 and 2 still validate unchanged.
11. **Record integrity.** `model_calls` is present in the record and the record validates as one document before admission.
12. **No leakage.** Cache and token counters reach no feature, no gate decision, and neither verdict. The information wall stays green.
13. **No secrets.** The API key and authorization headers appear in no log, exception, record or fixture.

**Provider-gated**, requiring a credential but no cluster. Caching has nothing to do with Kubernetes and must not be coupled to the cluster lifecycle:

14. **Live cache read.** Two consecutive requests sharing a prefix produce `cache_read_input_tokens > 0`.
15. **TTL.** The configured TTL is the campaign's single value and appears in `cache_policy.ttl`.

## 6. Open at Milestone 9

1. **Re-verify the provider's caching parameters before the prompt is frozen.** The minimum cacheable prefix length is the one that would silently disable caching if the chosen model has a higher threshold than the prefix is long; a prompt below the minimum is processed uncached with no error. Detection is that both cache counters come back zero.

2. **What `totals.agent_seconds` measures.** The field exists (`schema.Totals`) and the writer leaves it `None` (`records`' writer). Milestone 9 populates it, so its definition has to be settled before Milestone 10 reports runtime.

   The intended meaning is **wall-clock duration of `Agent.investigate`**, covering provider calls, tool execution, and retry backoff. Summing `model_calls[*].latency_ms` would be the tempting alternative and is the wrong one: it omits the time spent running the eight read-only tools against the cluster and the backoff between retries, both of which are part of how long an investigation actually takes. Confirm and record before the pilot freeze.

## Appendix: provider facts observed 2026-11-29

Informative, not normative. Re-verify before the pilot and record the pricing snapshot used for analysis.

| Property | Value |
|---|---|
| Minimum cacheable prefix | 512 tokens (Sonnet 5.5, Haiku 5.5, Opus 5.5); 1,024 (Sonnet 5, Sonnet 4.x, Opus 4.x); 4,096 (Haiku 4.5) |
| Default TTL | 5 minutes; lifetime refreshed on a hit with no extra write charge; clock starts at request start |
| Alternative TTL | 1 hour |
| Cache write | 1.25x base input (5 minute), 2x (1 hour) |
| Cache read | 0.1x base input; 0.05x on Sonnet 5.5 and Opus 5.5 |
| Breakpoints | 4 per request; top-level automatic caching uses one |
| Prefix order | `tools` → `system` → `messages` |
| Sonnet 5.5 rates | $2 / $10 per MTok; 5m write $2.50; 1h write $4.00; cache read $0.10 |

SafeOps' static prefix is the system prompt plus eight tool schemas, roughly 2,000 tokens, which clears 512 and 1,024 but not 4,096.

## Amendment, 2026-11-30: Milestone 9 Phase 0 — §6 closed

### §6.1 The production prefix clears the cacheable minimum, and caching was observed

**Minimum.** 512 tokens for `claude-sonnet-5-5`, per the provider's current caching documentation, agreeing with this decision's appendix.

**Measurement method.** No length estimate and no separate token-count call were used. The prefix was measured by the provider's own cache counter, two requests identical in everything except the incident (user) message:

- Explicit `cache_control` at the end of the system block, plus top-level automatic caching (§2).
- The eight real SafeOps tool schemas, non-strict (0027 §14.2 amendment), unchanged.
- `claude-sonnet-5-5` with the frozen 0027 parameters, streamed, Anthropic SDK 2.14.0, `max_retries=0`, 2026-11-30.

The second request's `cache_read_input_tokens` is exactly the length of the prefix the explicit system breakpoint covers: tools, system, and the provider's tool-use preamble.

| Request | `input_tokens` | `cache_creation_input_tokens` | `cache_read_input_tokens` | Shows |
|---|---|---|---|---|
| A, incident 1 (fresh prefix) | 4 | 2,157 (`ephemeral_5m`; `ephemeral_1h` 0) | 0 | cache **creation** |
| A's tool turn, content echoed, tool result appended | 2 | 132 | 2,157 | **read** through the automatic breakpoint |
| B, incident 2 (same prefix) | 4 | 127 | **2,030** | **read** through the explicit system breakpoint: the prefix is 2,030 tokens |

**The measured prefix is a lower bound on the production one.** The frozen system prompt and the tool descriptions are written in Milestone 9B. The spike sent the eight schemas with no descriptions and a ten-token placeholder system text. Everything 9B adds lengthens the prefix, so the production prefix is at least about 2,020 tokens, roughly four times the minimum. The silent-uncached failure §6.1 warns about cannot occur on this model unless the tool set itself shrinks.

**Usage fields the SDK exposes**, as `Message.usage`:

- `input_tokens`, the uncached remainder;
- `output_tokens`;
- `cache_creation_input_tokens`;
- `cache_read_input_tokens`;
- `cache_creation.ephemeral_5m_input_tokens` and `cache_creation.ephemeral_1h_input_tokens`.

Every write observed was 5-minute, matching the single campaign TTL (§3). §4.1's arithmetic held on every response: for request A's tool turn, 2 + 132 + 2,157 = 2,291 input tokens.

**Still owed by Milestone 9B.** Acceptance tests 14 and 15 (§5) re-measure on the **frozen** prompt and tool descriptions before the pilot, and record the counts. This amendment proves eligibility; it does not replace that check.

### §6.2 `agent_seconds` is defined

`totals.agent_seconds` is **the wall-clock elapsed time spent inside `Agent.investigate(...)`**, measured on the monotonic clock from the call's entry to its exit.

**It includes** every provider request made inside the investigation (streaming time included), every diagnostic tool executed against the cluster, SafeOps-owned retry backoff between attempts, and the loop's own work between them.

**It excludes** fault injection, fault verification before the agent is invoked, the post-fault snapshot, alert and context construction, parsing and routing after `investigate` returns, the gate and executor, stabilization, effectiveness and harm verification, cleanup, and total run duration (`wall_seconds`). It is **not** the sum of `model_calls[*].latency_ms`, which omits tool execution and backoff.

**Measured by the runner, around the call, however it exits.** That is a normal return, or a raise such as 0027 §7's `max_tokens` harness failure: the same `finally` ownership as the ledger (§4.5). A run whose agent stage raised therefore still records how long the investigation ran.

**Ownership across Milestone 9:**

- **Milestone 9A** leaves `agent_seconds` null. There is no investigation loop yet, so there is nothing truthful to time.
- **Milestone 9B** populates it exactly per this definition, with tests across:
  - a normal investigation;
  - provider calls and executed tools;
  - retry backoff;
  - provider failure;
  - refusal;
  - step-limit termination.

**Version 3's record-checkable consequences** (9A): a non-null `agent_seconds` is at most `wall_seconds`, since both are monotonic and the investigation lies inside the run, and is never present on a pre-agent discard, which never invoked the agent.

## Amendment, 2026-11-30: Milestone 9A — the version-3 ledger as implemented

Milestone 9A implemented the complete version-3 shape and its rules, so that Milestone 9B populates the ledger without changing what version 3 means. `safeops/experiment/schema.py` has `ModelCallUsage`, `CachePolicy`, `ProvenanceV3`, `RunRecordV3` and `_version_3_problems`. The tests are in `tests/test_m9a_records.py`.

**Shape**, exactly §4.4's fields:

- `call_index` is 0-based and must equal the entry's position, so `0..n-1` in order.
- `outcome` is `response` or `provider_error`.
- `stop_reason` and `refusal_category` are non-empty strings or null. Both are open sets.
- The four token counters are non-negative integers or null.
- `latency_ms` is a non-negative number, never null.
- Unknown keys are refused, so no `cost_usd` and no `cache_hit` (§4.7).

**Per attempt:**

- **`provider_error`:** both stop fields null, and all four counters null. A zero is refused: unknown is not zero.
- **`response`:** `stop_reason` recorded. `tokens_out` recorded, since `usage.output_tokens` is always present. The SDK (2.14.0) types the two cache counters as optional, so either may be unknown (null). If one is, `tokens_in` (their sum with `input_tokens`) is unknown too and must be null, never a partial sum. When both are known, `tokens_in` is recorded, and it is at least their sum (§4.1). The provider reported both as integers on every Phase 0 response.
- **`refusal_category`:** only when `stop_reason == "refusal"`, and it may still be null there.

**Across attempts:**

- **§9.** Four `provider_error` entries in a row exhaust a logical call and end the investigation, so nothing follows them.
- **A pre-agent discard** has `model_calls == []` and a null `agent_seconds`.
- **A non-empty ledger** requires the adapter's provenance: `provider`, `model_id`, `model_parameters`, `prompt_hash`, `tool_schema_hash` and `cache_policy`.
- **A trajectory** additionally requires `cache_policy`.
- **Trajectory steps** carry null tokens.
- **Totals.** `totals.tokens_in` and `totals.tokens_out` are the known-total over the ledger: any null makes the total null, and an empty ledger gives exactly 0.
- **`agent_seconds`**, when set, is at most `wall_seconds`.
- **The ledger agrees with how the loop ended** (0027 §4, §7), whenever it is non-empty:
  - every response before the last has `stop_reason == "tool_use"`, because nothing else continues the loop;
  - a last call that exhausted four attempts ends as `provider_failure` or at an agent-stage discard, and `provider_failure` requires one;
  - `valid_action`, `no_action` and `invalid_output` end on an `end_turn` response;
  - `model_refusal` ends on a `refusal` response;
  - `step_limit` ends on a `tool_use` response (the 16th request, not dispatched).

  So `max_tokens` and `model_context_window_exceeded` can only end an agent-stage discard, never a parsed outcome. An unfamiliar stop reason likewise fails the agent stage loudly and is stored on that discard.

**What version 3 deliberately does not tie to the ledger.** Reaching the agent stage, or holding a `proposal_status`, does not require an attempt: an empty ledger makes no claim about how the loop ended. A record cannot tell a model-driven agent from a fabricated one: Milestone 9A's fabricated runs and live runs, which made no provider request, legitimately carry `[]`. Equating "agent stage reached" with "provider attempt made" would make every such record invalid or force fake ledger entries. Milestone 9B's runtime tests (§5 tests 6, 8 and 9) prove that a model-driven run records every attempt.

**`cache_policy`** is `{enabled: bool, strategy: non-empty string, ttl: "5m" | "1h"}` in provenance, null until the adapter exists. A 1-hour TTL is a value change, not a schema change (§3).

**Naming.** The 2026-11-29 amendment above (§4.6) calls the post-fault window `postfault_window`. Decision 0028's revision renamed it `fault_verification_window`, and that is the field version 3 has.

**Open for 9B.** R2 (decision 0017 §1) starts at the first trajectory step or action attempt. An operator interrupt at the agent stage after provider attempts but before any tool step therefore writes no record today. §4.5 asks the ledger to survive however the agent stage ends. Whether a non-empty ledger also starts R2 is a 9B decision. Relaxing the rule then is backward-compatible, since every 9A record has `[]`.

**Ownership in 9A.** The runner creates `data["model_calls"] = []` at the start of every run, the list 9B's recorder writes into (§4.5). The writer refuses to build a record without a ledger list, so a missing ledger is a loud harness bug, never a silent "no attempts". `agent_seconds` stays null (§6.2).

## Amendment, 2026-11-30: Milestone 9A review — steps against tool requests, provider attempts without a trajectory, and carry-forwards for 9B

A final Milestone 9A review checked the version-3 ledger against the trajectory, the stop-reason mapping and run timing before the adapter exists.

**One more record rule (version 3, non-empty ledger only).** 0027 §3 and §4 dispatch a step only from a response with `stop_reason == "tool_use"`, one tool per response. So a record never has more trajectory steps than `tool_use` responses in `model_calls`.

The count may be lower: a tool request rejected before dispatch, or the 15-step cap's 16th request, is a `tool_use` response with no step. An empty ledger makes no claim, as before.

**Provider attempts with no trajectory are legal only at an agent-stage discard. This is settled; nothing new is decided here.** The agent stage can raise after provider attempts and before any step. 0027 §7's `max_tokens` and `model_context_window_exceeded`, a non-transient provider error, and an unmapped stop reason all do that. §4.5 and §5 test 8 require the runner-owned ledger to survive on that discard. The runner records the trajectory only when `investigate` returns (`runner.py`, stage `agent`), so such a record has `model_calls` non-empty and `trajectory` null, at stage `agent`, cause `infrastructure_failure`.

Every other case is already excluded by version 1's stage rules:

- A discard at `parse` or later, and a completed run, must carry a trajectory, because the agent stage produces it.
- A pre-agent discard must have `[]`.

The implication is not symmetric. A trajectory requires the agent's provenance, but a non-empty ledger does not require a trajectory.

Exhausted retries return normally (§4.5). The agent then returns its trajectory, possibly `[]` but never null, and `provider_failure` is discarded at `route_proposal`.

**Refusal categories stay optional; this is frozen, not deferred.** §4.4 already says a refusal's category "may itself legitimately be null". The locked SDK (2.14.0) agrees: `RefusalStopDetails.category` is Optional and documented as null "when the refusal doesn't map to a named category". The one-way guard stays: a category appears only on a refusal.

**Carry-forwards to Milestone 9B. These need the real adapter and loop, so they are not version-3 rules yet.**

1. **Provider latency nesting.** Per 0027, provider calls are sequential: one at a time, no parallel tools, and retries in series. Suppose `latency_ms` spans one attempt in full, including complete stream consumption, and `agent_seconds` spans `investigate` (§6.2). Then, whenever every value is known, `sum(model_calls[*].latency_ms) / 1000 <= agent_seconds <= wall_seconds`.

   9B confirms that its latency measurement satisfies that premise, then adds the rule with a test and a mutant, or records why it doesn't hold. Until 9B, `agent_seconds` is null, so the rule would be vacuous.
2. **The first real refusal.** At the first safe, organic refusal seen during 9B acceptance, record the actual response and SDK shape (`stop_reason`, `stop_details.type`, `category`) and confirm §4.4's optional category against it. Do not spend a request manufacturing one.
3. **Non-transient provider errors.** Version 3 already requires `provider_failure` to end on four exhausted attempts (the 2026-11-30 9A amendment). 9B's error mapping must therefore send a non-retryable error (for example 400, 401 or 403) down the agent-stage infrastructure path, not to `provider_failure`, with a test.
4. **`step_limit` with a ledger.** 0027 §4 implies exactly 15 steps and a final `tool_use` response. Once 9B's loop exists, decide whether `step_limit` with a non-empty ledger should require `len(trajectory) == 15` in the record, with a test and a mutant.
5. **R2 and operator aborts** are still open, as recorded in the Milestone 9A amendment above. An interrupt at the agent stage with a non-empty ledger and no tool step writes no record today, and version 1's `operator_abort` rule would refuse one. If 9B records such runs, that rule is relaxed by amendment first, before the adapter depends on it.

## Amendment, 2026-11-30: Milestone 9B-1: provider latency (CF1), operator aborts (CF5), and the recorder

Milestone 9B-1 built the adapter offline (`safeops/models/adapter.py`; decision 0027's 9B-1 amendment covers the request, the error classes and the provider-visible surface). This amendment closes the 9A carry-forwards that belong to this decision.

### CF1: what `latency_ms` measures, and the nesting rule

**Definition.** `latency_ms` is the monotonic time of one provider attempt, × 1000. It runs from immediately before `client.messages.stream(...)` is entered until `get_final_message()` has returned the complete message, or until the attempt raises. It covers connecting, the request, waiting for the response, and reading the whole stream. It excludes building the request, normalizing the response, recording the row, and the backoff wait before the next attempt. A failed attempt's latency runs to its raise. Tests with a fake clock pin both boundaries (`tests/test_m9b1_adapter.py`; mutant `M9B1-14` moves the start past the request).

**The relation holds.** Attempts are sequential: one tool per response (0027 §3), retries in series, one thread. All of them happen inside `Agent.investigate`, and `agent_seconds` times exactly that call (§6.2) on the same monotonic clock. So whenever `agent_seconds` is set:

```text
sum(model_calls[*].latency_ms) / 1000  <=  agent_seconds  <=  wall_seconds
```

**Implemented now** as a version-3 rule (`schema._version_3_problems`, mutant `M9B1-6`). It is vacuous until 9B-2 populates `agent_seconds`, and it needs nothing else the record lacks. Its tolerance is 1e-6 s (`LATENCY_ROUNDING_S`), which absorbs only the float rounding of the milliseconds conversion; a real overlap is orders of magnitude larger. Failed attempts count: their latency is recorded and never null.

**Binding on 9B-2:** the adapter's and the runner's monotonic readings must come from one clock. That holds by default (`time.monotonic`). A test that fakes one clock must fake both coherently, as the 9A review required for the recovery windows.

### CF5: an operator abort before R2 writes no record (owner decision, 2026-11-30)

The 9A amendment left open whether a non-empty ledger starts R2. **It does not.** The existing contract stands:

- R2 starts at the first recorded trajectory step or the first action attempt (`runner._handle_failure`).
- An interrupt before that re-raises and writes no record, even if provider attempts were made.
- Version 1's rule that `operator_abort` exists only under R2 is unchanged, so a record of such an abort would be refused (`tests/test_m9b1_records.py`).

An operator abort is not an experimental outcome, and the attempts of a run that was never recorded are not campaign evidence.

Two consequences:

- An abort is never Case C. That shape (a non-empty ledger and a null trajectory) remains exclusively the agent-stage `infrastructure_failure` discard.
- The adapter records no row for an attempt cut short by a `BaseException`; the interrupt propagates untouched.

No schema, runner or 9A rule changed.

### The recorder (§4.5), as built

`ModelCallRecorder(entries)` appends one row per attempt, in the `model_calls` shape, with `call_index` assigned in order. `AnthropicAdapter.attempt` records the row the moment the attempt ends, success or failure, before anything is raised. 9B-2 constructs the recorder over the runner's own `data["model_calls"]` list, which 9A already creates at the start of every run. A raise anywhere in the agent stage then leaves every row in the record, with no `finally` copy needed. Runner integration is 9B-2's.

**Refusal categories** stay optional as frozen by the 9A review amendment. The adapter reads `stop_details.category` only when `stop_reason == "refusal"`. A category, a null category and an absent `stop_details` are all tested, offline only; no refusal was requested.

### Carry-forwards, as they stand after 9B-1

1. **Latency nesting:** closed above. Rule implemented; populating `agent_seconds` is 9B-2's.
2. **The first organic refusal:** still 9B-2's, only if one occurs naturally.
3. **Non-transient errors take the infrastructure path:** closed by decision 0027's 9B-1 amendment.
4. **`step_limit` and 15 steps:** closed by decision 0027's 9B-1 amendment. The rule holds for every version-3 `step_limit` record, ledger or not.
5. **R2 and operator aborts:** closed above.

## Amendment, 2026-12-01: Milestone 9B-2: runner integration, timing and the per-run agent

Offline only. No provider request and no cluster command is evidence for anything here (see decision 0027's Milestone 9B-2 amendment for the one accidental exception, and why it is not evidence).

### The ledger is the runner's, as built

- **Where the list lives.** `ExperimentRunner.run` creates `data["model_calls"] = []` at the start of every run, as since 9A.
- **Who appends to it.** At the agent stage, `_agent_for_run` builds `ModelCallRecorder(data["model_calls"])` over that very list, and the agent's adapter appends one row per attempt to it.
- **Survival.** Nothing is copied back. Rows survive a normal return, retries, retry exhaustion, a non-transient failure, a harness limit, an exhausted response budget, a protocol failure and every later stage.
- **Pinned by** a test asserting the recorder's list *is* the list finalized (`test_the_factory_gets_this_runs_recorder_and_tool_context`).

### The per-run agent: an optional factory, and `investigate(context)` unchanged

- **`investigate` is unchanged.** `Agent.investigate(context)` still takes the `IncidentRuntimeContext` only and returns `(raw_model_output, trajectory)` (§6, the wall's surface).
- **The real `Agent` gets its operational dependencies through keyword-only constructor arguments, for one run:**
  - the provider adapter;
  - the runner's recorder;
  - the run's `ToolContext`;
  - the monotonic clock.
- **No rebinding.** There is no setter or bind method, and nothing per-run is stored on a runner-lifetime object.
- **The runner takes exactly one agent source.** `agent=` is the historical injected instance, used unchanged by every run. `agent_factory=` is a `Callable[[ModelCallRecorder, ToolContext], Agent]` called once per run at the agent stage. Passing both, or neither, is a `TypeError`.
- **Fabricated agents still work.** Every test that injects `agent=...` runs unchanged, and the injected path builds no recorder, no `ToolContext` and no client.
- **`ToolContext` is built only on the factory path.** `ToolContext.for_run` constructs the reader client, whose credential exists only on a bootstrapped machine.

### Wiring builds no provider client

- **`build_runner()` passes `agent_factory=safeops.agent.loop.agent_factory()`.** Calling `agent_factory()` only returns the factory. Each invocation, at a run's agent stage, builds that run's `AnthropicAdapter`, and so its client (`make_client()`), and then its `Agent`.
- **The point is not credentials.** The locked SDK (2.14.0) constructs a client without a key and fails only at request time, so "no key" proves nothing.
- **The point is to keep two things out of wiring:**
  - creating a live HTTP client and its connection pool;
  - making the adapter's `monotonic=` and `sleep=` seams runner-global instead of per-run.
- **The two boundaries together.** Importing the provider code creates no client (decision 0029 rule 3), and constructing the runner creates no client.
- **Pinned by** `test_build_runner_constructs_no_provider_client`. It patches `safeops.models.adapter.make_client` and `anthropic.Anthropic.__init__` to raise, and wiring still succeeds.
- **Explicit client injection stays available.** `agent_factory(client=...)` is used by the offline tests.
- **Not done here.** Sharing one client across runs would be a separate reviewed optimisation.

### `agent_seconds` (§6.2), as built

- **What it measures.** The runner reads its `_monotonic` immediately before `run_agent.investigate(context)` and again in a `finally`. That covers provider streaming, SafeOps retry backoff, tool execution and loop processing, and nothing outside the call.
- **Written raw.** The difference is the raw monotonic delta, never rounded (0027's 9B-1 review). The writer takes it as a new writer input (`RECORD_FIELDS` gains `agent_seconds`) and stores it in the existing `totals.agent_seconds`. No schema field was added.
- **When it is null.** Only when `investigate` was never invoked:
  - a pre-agent discard;
  - a failure building this run's `ToolContext` or agent.
  The version-3 rule that a pre-agent discard has null `agent_seconds` holds.
- **Injected agents are timed too.** A fabricated injected agent is invoked, so its run is timed. Two live tests that asserted null for 9A's fabricated agent now assert `0 <= agent_seconds <= wall_seconds`.

### Two clock families, deliberately separate

- **Wall-clock datetimes.**
  - `ToolContext.not_before` is `data["clock_before_load"].host_after`: the later host reading of the clock probe taken immediately before `start_workload` (decision 0023 §16).
  - The incident's `now` is the runner's `_wall_clock`.
  - Never a monotonic reading.
- **Monotonic durations.**
  - `wall_seconds` and `agent_seconds` come from the runner's `_monotonic`.
  - Each attempt's `latency_ms` comes from the adapter's `monotonic`.
  - Each tool step's `latency_ms` comes from the agent's `monotonic`.
- **Production.** `agent_factory()` defaults both the adapter and the agent to `time.monotonic` and `time.sleep`. The runner's `_monotonic` default is `time.monotonic`, the same clock (a test pins the identity).
- **Tests.** The offline tests hand one fake clock to the runner, the adapter and the agent, plus a fake `sleep` that records each wait and advances that clock. Timing is then exact, and the 2.0, 4.0 and 8.0 s backoff is asserted without waiting. Both rules are checked on stored records:
  - `agent_seconds <= wall_seconds`;
  - CF1, `sum(latency_ms)/1000 <= agent_seconds + LATENCY_ROUNDING_S` (1e-6).

### Adapter provenance in production records

- **The value.** `ProvenanceSource(adapter=...)` merges the six adapter fields into each record's provenance: `provider`, `model_id`, `model_parameters`, `prompt_hash`, `tool_schema_hash`, `cache_policy`.
- **Where it comes from.** `build_runner` passes `safeops.models.request.surface_provenance()`, which is `request_provenance` read off a request `build_request` builds. Only `messages` varies within an investigation (0027 §10), and nothing recorded depends on it.
- **Pinned by** an end-to-end test asserting that every request body the offline provider received hashes to the record's `prompt_hash` and `tool_schema_hash`, with the same `model_id` and `cache_policy`.
- **Without an adapter.** An injected agent with no provider still records null adapter provenance, as before.

### CF5 unchanged

A `KeyboardInterrupt` during `investigate`, after an attempt and a dispatched step, still writes no record. R2 starts only when `investigate` returns a trajectory (`test_an_operator_abort_before_r2_writes_no_record`).

## Amendment, 2026-12-01: cross-reference correction, §12 is §11.8

Found while writing decision 0030. This decision cites **§12** three times as the run record:

- the design-refs line at the top;
- §1's opening, "the provenance block (§12)";
- §4.7's "No `cost_usd` field, per §12".

In the design as frozen (Revision 5.1) the run record is **§11.8**. §12 is "Testbed and topology". The three citations are off by a section renumbering that predates this decision. The original text above stands as written; read all three as **§11.8**.

Nothing in this decision's substance depends on the number. §4.7's rule holds unchanged: store tokens, derive cost at analysis time from versioned pricing, no `cost_usd` field. Decision 0030 §2 restates that rule on this authority and §10 records how the stale pointer was found. No schema version, no field and no frozen value changes here.

## Amendment, 2026-12-01: Milestone 9B-3: the final cache proof

The final cache measurement on the final provider surface. It supersedes the Phase-0 measurements, which are historical only.

**Conditions.**

| | |
|---|---|
| Provider | `anthropic` |
| Model | `claude-sonnet-5-5` |
| SDK | `anthropic` 2.14.0 |
| `prompt_hash` | `sha256:ae56bf65d3e436fcc76b020483cc2e514523430c4c544dd3e2937fdf620a6275` |
| `tool_schema_hash` | `sha256:d77966a32c6decba6f4d101cc05f92929f7f8e6215c76255c6da8bd8addc041b` |
| Cache policy | `{enabled: true, strategy: system-explicit-plus-automatic-v1, ttl: 5m}` |

- **Path.** Production code throughout: the request builder, the adapter and the production client.
- **Requests.** Two identical requests, for an incident other than the acceptance case. These were 2 of the 9B-3 pass's 12-request budget (`tests/test_m9b3_provider_live.py::test_final_cache_proof_on_frozen_surface`, decision 0027's 9B-3 amendment).

**Observed.**

| Request | `input_tokens` | `output_tokens` | `cache_creation_input_tokens` | `cache_read_input_tokens` | `ephemeral_5m_input_tokens` | `ephemeral_1h_input_tokens` |
|---|---|---|---|---|---|---|
| 1 | 4 | 50 | 4,921 | 0 | 4,921 | 0 |
| 2 | 4 | 50 | 0 | 4,921 | 0 | 0 |

- **Cache creation and read.** Request 1 wrote the prefix to the cache; request 2 read the same 4,921 tokens back, with nothing written.
- **The prefix is cacheable.** 4,921 tokens is the system block, the tools and the incident.
- **One TTL.** Every response with a TTL split reported 0 one-hour tokens. This held on both cache-proof responses and all five acceptance responses.
- **The split matched.** On all seven responses, `ephemeral_5m_input_tokens + ephemeral_1h_input_tokens` equalled the flat `cache_creation_input_tokens`. This is an observation about the provider's accounting, not a SafeOps invariant.
- **§4.1 arithmetic held.** On every response, the ledger's `tokens_in` equalled `input_tokens + cache_creation_input_tokens + cache_read_input_tokens`: 4,925 on both cache-proof responses.

**A limit on what the record can show.** The SDK exposes the TTL-split creation counters when a response arrives. Version 3 stores only the aggregate `cache_creation_input_tokens`. So "no mixed TTL" is acceptance evidence, not something a later version-3 record can re-derive. Introducing any provider or server-tool configuration capable of mixed-TTL writes requires schema review before use. No price was looked up and no cost computed (decision 0030 owns that).
