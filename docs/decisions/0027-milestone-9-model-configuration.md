# 0027 — Milestone 9 model configuration and provider contract

**Status:** Accepted (2026-11-29), before Milestone 9. Settles what the model adapter sends and what must be frozen before the pilot.
**Design refs:** §9 (`ProposalStatus` and discards), §10.8 (freeze discipline), §11.4 (the agent loop, step cap 15), §12 (run-record provenance); decisions 0023, 0025, 0026

## Why this exists separately from 0026

0026 covers prompt caching and usage accounting. This covers what the adapter sends: which model, which parameters, and what must not change mid-investigation. They are separated because they are reviewed by different criteria — caching is a cost decision, this is an experimental-condition decision — and because §2 and §3 below would otherwise be buried inside a document about billing.

Three findings here would have failed Milestone 9's first request or quietly degraded every run.

## 1. The design's `model_parameters` example is illustrative

§12's run-record example shows:

```json
"model_parameters": {"temperature": 0.0, "max_tokens": 4096}
```

The design is frozen (§10.8), so this decision records what implementation found rather than editing it.

That block is illustrative, not a specification. The same example shows `"schema_version": 5` while the implemented constant is `SCHEMA_VERSION = 2`, so its values were never meant to be copied literally. Milestone 9 records the parameters the chosen provider actually accepts.

## 2. Sampling parameters would fail on the intended model

Claude Sonnet 5.5 is the intended model. Its documentation states that **setting `temperature`, `top_p` or `top_k` returns a 400 error.** An adapter written from the design example verbatim fails on its first request.

**Milestone 9 sends no sampling parameters.** `model_parameters` in the run record holds what was actually sent and omits all three.

This loses nothing the experiment relied on. `temperature: 0.0` expressed an intent to reduce run-to-run variance, which is why §10 budgets `k` trials per `(fault, seed)` cell and §18 sets `k` from measured pilot variance. The variance is measured, not assumed away by a parameter.

## 3. Tool-call cardinality is frozen, not left to implementation

**Parallel tool use is on by default**, and a single assistant turn may contain several `tool_use` blocks. SafeOps defines one `TrajectoryStep` as one tool call (`safeops/domain.py:40`), so with parallel calls left on, one model turn could produce three trajectory steps. Three consequences, all bad:

- The step cap of 15 (§11.4) stops having a single meaning. Fifteen model turns, or fifteen tool calls?
- Provider usage is reported per request, not per `tool_use` block, so per-step token attribution becomes undefined. This is the second half of 0026 §4.2's argument.
- 0025's recoverable-evidence classifications reason about what the agent observed at a step. A step that is one third of a turn muddies that.

**Milestone 9 freezes:**

```json
"tool_choice": {"type": "auto", "disable_parallel_tool_use": true}
```

`disable_parallel_tool_use` sits inside the `tool_choice` object; it is not a top-level request parameter. With `auto` and parallel use disabled, the model calls at most one tool per response and may still answer in plain text without calling one, which `recommended_action = None` requires (§11.4).

**The forced modes are unavailable anyway.** Sonnet 5.5 rejects `tool_choice` of `{"type": "any"}` or `{"type": "tool", ...}` with a 400. Only `auto` and `none` are supported, so `auto` is both the right choice and the only usable one.

`tool_choice` is a frozen condition, not an implementation detail: it shapes the trajectory, and therefore the evidence 0025 classifies.

## 4. What the 15-step cap counts

Disabling parallel tool use removes one ambiguity. It does not remove this one, and the count is load-bearing: `safeops/experiment/runner.py:248` rejects a run whose declared `trajectory_steps` disagrees with the recorded trajectory length, and `safeops/agent/parser.py:134` passes the same count into proposal validation, where it bounds which evidence indices are acceptable. An unsettled definition therefore propagates into what counts as valid evidence.

**The definition:**

```text
MAX_STEPS = 15 counts executed read-only tool calls.

One successfully attempted tool invocation creates exactly one
TrajectoryStep.

Provider requests are not trajectory steps. The initial request and the
final answer-or-refusal request consume no step budget.

After the 15th tool result is returned, the model is called once more so
it can reason over that result and produce its proposal.

If that final response requests a 16th tool instead of terminating, the
tool is NOT executed. The loop terminates STEP_LIMIT with
trajectory_steps == 15.
```

**Why the model gets that last call.** Two reasonable implementations differ here: stop the moment the 15th tool returns, or hand back the 15th result and let the model reason over it. The first wastes the 15th tool, since the agent never sees what it asked for, and it would make the effective budget 14 observations plus one discarded one. The second is what a step cap is normally understood to mean.

This also confirms that the number of provider calls never equals the number of trajectory steps — there is always at least one more call than there are steps — which is the second reason 0026 §4.2 keeps usage in a separate ledger.

## 5. Thinking configuration

Sonnet 5.5 runs adaptive thinking by default at `high` effort. The surrounding constraints are tighter than they appear:

- `thinking: {"type": "disabled"}` returns a 400. There is no way to turn thinking off.
- Manual budgets, `{"type": "enabled", "budget_tokens": N}`, return a 400.
- To suppress up-front thinking, `{"type": "between_tools"}` is the only route, and it is accepted at `low`, `medium` and `high` effort only. At `xhigh` or `max` it returns a 400.
- `between_tools` takes no other field; `display`, `budget_tokens` or `block_binding` alongside it returns a 400.
- Under `between_tools`, effort cannot change mid-conversation.

**Milestone 9 freezes adaptive thinking at `high` effort**, which is the documented default and the configuration that imposes no further constraints.

Effort is frozen now rather than left open, because an unstated default becomes an accidental experimental condition. If a pilot comparison shows a lower effort gives materially similar investigations at lower cost, that is an amendment before the final freeze, with the comparison reported.

**Adaptive versus `between_tools` is an experimental choice, not a performance knob.** Up-front thinking before each tool call plausibly changes which tools the agent reaches for and therefore the evidence it gathers, which is the thing the experiment measures. Adaptive is the default and the frozen choice; changing it is a change of condition.

## 6. Thinking blocks are echoed back unmodified, and go no further

When the model calls a tool, the assistant content — including `thinking` and `redacted_thinking` blocks with their signatures — must be returned unchanged alongside the `tool_use` block before the `tool_result`. The provider's requirement is to "pass thinking blocks back complete and unmodified" and to echo the assistant message exactly as received.

**The failure mode here is silent.** Dropping thinking blocks loses the reasoning in them without raising an error. A loop that rebuilds assistant turns from text rather than echoing the received content would not crash; it would quietly produce a worse-reasoning agent on every run of the campaign, and the experiment would measure a handicapped agent without anyone noticing. That makes this an experimental-validity requirement, not only an API one.

It also matters for 0026: a rebuilt assistant turn changes the cached prefix and throws away the cache.

**Replayed to the provider, and nowhere else.** Thinking blocks are transient provider conversation state. They are not:

```text
trajectory evidence
EvidenceRef targets
run-record fields
feature inputs
gate inputs
inputs to either verifier
```

The separation is:

| Holds | Contents |
|---|---|
| Provider conversation history (transient) | full assistant block arrays: `thinking`, `redacted_thinking`, `text`, `tool_use`, and the `tool_result` turns, preserved exactly as the provider requires |
| SafeOps trajectory (recorded) | executed read-only tool calls and their bounded results, nothing else |
| `model_calls` (recorded) | provider usage and provenance, per 0026 §4 |
| `proposal` (recorded) | the final model-visible answer, parsed through 0025's contract |

This is an information-wall concern as much as a tidiness one. Thinking blocks are model-generated prose about the incident. Logging them into the run record would create a third description of the agent's reasoning, sitting beside the trajectory and the proposal, which 0025's evidence model does not account for and which the gate must never be able to reach.

## 7. The frozen Milestone 9 configuration

Chosen at Milestone 9, recorded in run-record provenance, frozen before the final campaign under §10.8:

```text
provider                 Anthropic Claude API
model_id                 claude-sonnet-5-5     # pinned, never a floating alias
max_tokens               chosen at M9
thinking                 adaptive
effort                   high
temperature/top_p/top_k  omitted
tool_choice              auto, disable_parallel_tool_use: true
max_steps                15
prompt                   frozen, hash recorded
tool schemas             frozen, hash recorded
message history          append-only
thinking blocks          replayed unmodified
cache policy             per 0026
```

**A pinned model ID, never an alias.** An alias that moves to a new snapshot mid-campaign changes the experimental condition silently, and the run record would name something that no longer behaves as it did.

## 8. Configuration is constant within one investigation

For the duration of a single `Agent.investigate` call, every value in §7 is constant. Two reasons, both load-bearing.

**Provenance.** An investigation is one experimental unit. A configuration that changes between step 3 and step 9 means the unit has no single condition, and the record's single `model_parameters` block would be a fiction.

**Caching.** Changing thinking mode, effort or `tool_choice` mid-loop invalidates the cached prefix, so the loop pays full price for a trajectory it had already cached. 0026's breakpoint policy assumes this constancy.

## 9. The conversation is append-only

Each turn appends. Earlier messages are never rewritten, reordered, summarised or dropped:

```text
system
initial incident context
assistant  (thinking + tool_use, echoed as received)
user       (tool_result)
assistant  (thinking + tool_use, echoed as received)
user       (tool_result)
...
assistant  (final proposal)
```

If the step cap is reached, the loop terminates with `Termination.STEP_LIMIT` (`safeops/agent/output.py`) rather than truncating history to continue.

## 10. Obligations already settled elsewhere

Milestone 9 inherits these. Collected here so the adapter's author does not rediscover them.

| Obligation | Source |
|---|---|
| The agent receives `IncidentRuntimeContext` only; no `fault_id`, seed, injection mechanism or remediation list | §6, §15 Rule 1; `tests/test_information_wall.py` |
| Step cap is 15 | §11.4 |
| The loop or adapter decides termination; the parser never infers it from prose | `safeops/agent/output.py`, 0025 D§3.1 |
| `Termination` is exactly `answer`, `refusal`, `step_limit`, `provider_failure` | `safeops/agent/output.py` |
| Transient provider errors: 3 retries with backoff, then `provider_failure`, excluded from the funnel and reported separately | §9 |
| `provider_failure` is not an agent outcome and must not depress proposal validity | §9 |
| Structurally invalid model JSON is `invalid_output`, never silently retried or repaired | §11.4 |
| The whole model response is one JSON object, no code fences, no surrounding prose. Relaxing this requires amending 0025 **before** the pilot freeze | 0025 D§3.3 |
| `recommended_action = None` is a first-class result, not a failure | §11.4 |
| `ToolContext` must consume the run's bound `condition.topology` and must not reload `config/topology.yaml` | 0025, FUTURE M9 OBLIGATION |
| The API key comes from an environment variable and enters no file, log, record, test or commit | CLAUDE.md |
| A malformed `AgentOutput` envelope is a harness bug, never `invalid_output` | `safeops/agent/output.py` |

The `ToolContext` row is the one carried forward from Milestone 8's closure and the only one needing a code change rather than adherence.

## 11. Acceptance tests for Milestone 9

1. **No unsupported parameters.** The request body for the configured model contains no `temperature`, `top_p` or `top_k`.
2. **Tool-call cardinality.** `tool_choice` is `auto` with `disable_parallel_tool_use` true, and no assistant turn in a recorded run yields more than one trajectory step.
3. **Thinking configuration.** The request sends adaptive thinking at `high`, and a test rejects `disabled` or a manual budget.
4. **Thinking replay.** The assistant content sent back on a tool turn is byte-identical to what was received, thinking blocks and signatures included. This test must fail if the loop rebuilds the turn from text.
5. **Thinking stays out of the record.** No `thinking` or `redacted_thinking` content appears in any run-record field, trajectory step or feature input.
6. **Pinned model.** `model_id` in provenance is an exact snapshot string; a floating alias is rejected.
7. **Constancy.** Across one investigation, every field in §7 is identical on every request.
8. **Append-only.** The message list at step *n* has the step *n−1* list as a prefix.
9. **Step cap boundary.** A loop whose 16th model response requests a tool executes no 16th tool, terminates `STEP_LIMIT`, and reports `trajectory_steps == 15`. A separate test asserts the model is called once after the 15th tool result.
9. **Termination mapping.** Each of the four `Termination` values is produced by a real adapter path, not only by fabricated envelopes.
10. **Topology binding.** `ToolContext` receives the runner's bound topology, and the `safeops.topology.load_topology` fallback counter stays at zero through a run, as 0025 requires.
11. **Wall.** `tests/test_information_wall.py` stays green with the adapter in the tree.
12. **No secrets.** No credential appears in any log, exception, record or fixture.

## 11. Open at Milestone 9

1. **`max_tokens`.** Needs to be large enough that a proposal is never truncated, since a truncated response becomes `invalid_output` and would be recorded as an agent mistake rather than a harness limit. Choose from observed proposal sizes in early runs, then freeze.
2. **Whether tool-input `strict` mode is used.** The provider offers schema-strict tool inputs, which would eliminate a class of malformed tool calls. This interacts with what `invalid_output` means for tool arguments as opposed to the proposal JSON, so it needs a decision rather than a default.
3. **Whether a second model runs as a comparison condition.** Not required by the acceptance criterion and it multiplies campaign cost by the number of models. If it happens it is a recorded condition and a separate cohort, never a mid-campaign change.
