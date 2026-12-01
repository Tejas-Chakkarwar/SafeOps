# Reference review notes (Appendix A)

Short, targeted passes, one per milestone that needs them. What we took, what we didn't, and why. Nothing here is code: no reference repository is imported, installed or copied.

## Milestone 4: fault spec schema and injector (2026-11-19)

Scope, per CLAUDE.md: ITBench's SRE scenarios and the AIOpsLab fault library, as a short pass. At the pinned ITBench commit (`c0309d4e`) there is no `scenarios/sre/`. The SRE scenarios live in `archive/scenarios/<n>/` and `library/faults/`, so those are what was read.

### ITBench

- **The injection is kept apart from the ground truth.** Each scenario has `scenario.yaml`, which says what is injected, and `groundtruth_v1.yaml`, which lists the expected alerts, the fault entities, the propagation chain and aliases.
  - **Taken, structurally:** SafeOps keeps one spec file per fault, as §9.5 says. But the loader parses `symptoms:` into its own type (`Symptom`). Only a `FaultVerification` holding that symptom reaches the alert generator, never the spec (decision 0015). The separation is enforced in code rather than by splitting files.
- **Alerts are named for symptoms, not faults.** Examples are `HighRequestErrorRate`, `KubePodNotReady` and `KubePodCrashLooping`, and they fire from real alert rules. Many different faults share one alert name. That matches §6: the alert names the symptom (`HighErrorRate`) and never identifies the fault.
- **ITBench retired its "modified environment variable" fault (v2.0.0)**, because non-generic faults are "prone to working in specific versions of applications and make it difficult to determine outcomes".
  - That's the same mechanism as `bad-deployment-config`. The risk doesn't transfer: SafeOps owns its testbed, the image is pinned by digest, and every run proves the symptom with `verify_fault_present` before the agent starts.
  - The lesson still applies, though: **a fault's effect depends on the application, so it must be verified every run, never assumed.** That's decision 0016.

### AIOpsLab

- **Each problem defines `start_workload`, `inject_fault`, `recover_fault` and `eval`.** The fault library (`generators/fault/inject_*.py`) applies faults with kubectl, Helm and Chaos Mesh. Misconfiguration faults, for example, run a script inside a pod.
- **There is no check, before the agent starts, that the fault produced a symptom.** The workload (`wrk` at a fixed rate) isn't measured either. A silent non-injection would be scored against the agent.
  - SafeOps' `verify_fault_present`, and the discard on silent non-injection (§11.2), exist precisely to close that gap.
- **Not taken:** injection through `kubectl exec` into pods. SafeOps' harness has no `pods/exec` (decision 0013), and config faults go through the pod template, so a rollback can repair them (decision 0007).

## Milestone 9B: HolmesGPT, before the investigation loop (2026-11-30)

Scope, per Appendix A: read how HolmesGPT bounds tool output and structures its investigation loop, before §11.3 and §11.4 are wired together. Two questions only. Source: `reference/holmesgpt` at `2154132de` (`reference/CLONED_SHAS.txt`; `git rev-parse HEAD` = `2154132de4fe50169d5adca10d7c9fd6d83ee734`). Files read: `holmes/core/tool_calling_llm.py` (the loop), `holmes/core/tools_utils/tool_context_window_limiter.py`, `holmes/core/truncation/compaction.py` and `input_context_window_limiter.py`, `holmes/core/safeguards.py`, `holmes/core/llm_rate_limit.py`, `holmes/plugins/toolsets/logging_utils/logging_api.py`, `holmes/common/env_vars.py`.

The repository ships its own `CLAUDE.md` and `AGENTS.md`, addressed to coding agents working on HolmesGPT. They are third-party data, were not followed, and influenced nothing here. SafeOps' CLAUDE.md, the design and the numbered decisions govern.

### Question 1: how tool output is bounded

- **Bounds are measured in model tokens, after the tool runs.** One result may use a percentage of the model's context window (`TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_PCT`, default 15, capped by `TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_TOKENS`). A result over budget is counted with the provider's tokenizer and then handled. Log tools add their own entry limit (`DEFAULT_LOG_LIMIT = 100`, overridable per call) and truncate by token count, oldest first.
- **Oversized results are spilled, not dropped.** The full result is written to a file under the session directory and the model gets a pointer, a preview and an instruction to `cat` the file with a shell tool (`spill_oversized_tool_result`).
- **Whole-conversation pressure is handled by compaction.** When the history nears the context window, an LLM summarizes older turns and the summary replaces them (`compaction.py`).
- **Repeated calls are refused.** An identical tool call with identical parameters in one session returns an error instead of running again (`safeguards.py`), on the stated assumption that the agent is read-only.

**SafeOps keeps its own approach.** Bounds are structural and decided before the call: entry counts, line caps, per-field character caps and point counts in `safeops.tools.contracts` (§11.3, decision 0023). They never depend on a tokenizer, a model or a context-window size, so a stored result's truncation flags can be re-derived from the record, which is what the evidence-consistency invariant needs. Rejected, with reasons:

- **Spill-to-disk plus a shell tool.** That needs file and shell access, and §11.3 allows exactly eight read-only tools and no arbitrary command. It would also put evidence outside the trajectory and its `result_digest`.
- **LLM compaction.** 0027 §11 makes the conversation append-only, and §6 requires assistant turns to be echoed unmodified. A summary would change the evidence the agent reasons over and the cached prefix (0026 §2).
- **Token-based truncation.** The result would depend on the model's tokenizer and so change if the model changed. That would break re-derivable truncation flags and make the trajectory a function of the provider.
- **Refusing a repeated call.** In SafeOps a repeated read is a legitimate observation (the state may have changed between calls). Refusing one would also be a SafeOps-authored rule inside the agent's investigation, with no decision behind it.

**Confirmed, nothing to adopt.** Bounding at the source, before the model sees anything, is the same principle as §11.3 and §15 Rule 12, so SafeOps already has it.

### Question 2: how the investigation loop is structured

- **`max_steps` counts model iterations, not tool calls.** On the last iteration HolmesGPT withholds the tools (`tools = None if i == max_steps`), forcing a text answer, and it raises "Too many LLM calls" if that still fails.
- **Tools run in parallel.** All tool calls in one response go to a thread pool (`max_workers=16`).
- **Retries are time-budgeted.** Random exponential backoff runs within a wait budget for capacity errors (rate limit, overload, 503). Quota exhaustion is excluded by matching message text. A 529 is recognized partly by finding `overloaded_error` in the exception text, because an upstream library rewrites the status.
- **An empty final answer is replaced** with a SafeOps-equivalent "the model ended with no answer" message.

SafeOps differs on each point, and decisions already settle all of them:

| HolmesGPT | SafeOps | Source |
|---|---|---|
| step = model iteration | step = one dispatched read-only tool call; provider requests are not steps; one extra call after the 15th result | 0027 §4 |
| tools withheld on the last iteration | the 16th `tool_use` is not dispatched; `STEP_LIMIT`; `tool_choice` and the tool set are constant within an investigation | 0027 §4, §10 |
| parallel tool execution | `disable_parallel_tool_use: true`: one tool per response | 0027 §3 |
| time-budgeted retry, message matching | count-bounded: four attempts, each one recorded in the ledger; classified by SDK type, status and `error.type` | design §9; 0026 §4.4; 0029 |
| empty answer replaced | an empty answer is `model_refusal`; text is never synthesized | 0025 D§3, `parser.parse` |
| history compaction | append-only | 0027 §11 |

**Adopted: one finding, as a test case, not code.** HolmesGPT has to recover an overload from error text because a wrapper library loses the status. The Anthropic SDK has the same hazard natively: an `error` event inside a streamed response is raised as a plain `APIStatusError` carrying the stream's HTTP 200, so classifying by status code alone would call a mid-stream `overloaded_error` non-transient. SafeOps reads the error body's `error.type` field (structured, not message text) for such errors. Decision 0027's Milestone 9B-1 amendment freezes this, with a test.

**Not adopted: the rest of the loop.** Its framework (LiteLLM), its approval flows, frontend tools, MCP toolsets, OAuth and conversation workers are all outside §11.4's scope. SafeOps writes its own loop with the SDK as a transport only (decision 0029).
