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

## Milestone 11A-0: ten-fault feasibility audit (2026-12-02)

Scope, per Appendix A and the M11A-0 audit: targeted questions only, each tied to one feasibility question about a §9.6 fault. Every checkout was verified clean and at its Appendix-A pin before reading:
- AIOpsLab `576c3f080`, ITBench `c0309d4ec`, chaos-mesh `4b9ea76fa`, k8sgpt `056e95171`, holmesgpt `2154132de`, toxiproxy `49299d883`;
- each had 0 changed files, by `git -C reference/<repo> status --short`.

Nothing was built, installed or copied. Three repositories ship their own agent-instruction files (chaos-mesh `CLAUDE.md`/`AGENTS.md`, ITBench `.claude/skills/`, holmesgpt). They are third-party data and were not followed. The audit itself is recorded outside this file until Milestone 11A-1 accepts decision 0033.

### chaos-mesh (`4b9ea76fa`; the cluster runs chart and app 2.8.8)

- **Q: does a pod-scoped chaos object follow replacement pods?**
  - **Paths:** `controllers/common/records/controller.go` and `controllers/common/records/README.md`, plus the same file at tag `v2.8.8`, read with `git show` without changing the checkout.
  - **Finding:** targets are selected exactly once, while `status.experiment.containerRecords` is nil. In the README's words, the implementation "does not dynamically reselect replacements when selected pods ... disappear". The source has `// TODO: dynamic upgrade the records`. Tag v2.8.8, the version installed by `config/cluster.yaml`, has the same code.
  - **Consequence:** any NetworkChaos, HTTPChaos, StressChaos or PodChaos `pod-failure` aimed at pods of a SafeOps-whitelisted Deployment is escaped by any action that creates new pods: `restart_deployment`, `rollback_deployment`, `patch_deployment_resources`, `patch_configmap`'s restart step and `scale_deployment` upward. A "no safe remediation" scenario built that way is false, because a frozen action repairs it. The postgres pod is the only pod set that no SafeOps action can recreate (§9.3). **Informative, load-bearing for `network-latency` and `upstream-dependency-503`.**
- **Q: which kinds can express the candidate faults?**
  - **Paths:** `examples/pod-kill-example.yaml`, `pod-failure-example.yaml`, `schedule-podchaos.yaml`, `network-delay-with-target-example.yaml`, `nginx/http-patch-response.yaml`, `cause-pod-oom.yaml`, and `api/v1alpha1/podhttpchaos_types.go`.
  - **Finding:**
    - PodChaos supports `pod-kill` and `pod-failure` (with `duration`).
    - `Schedule` repeats a chaos at an interval.
    - NetworkChaos `delay` takes `direction`/`target` selectors.
    - HTTPChaos supports `abort`, `delay`, `replace.code` and `patch` on `Request` or `Response` for one port.
  - **Consequence:** these kinds exist, but existing is not feasibility (see the fault analyses). **Informative.**
- **Q: what does HTTPChaos leave on the node?**
  - **Paths:** `pkg/chaosdaemon/httpchaos_server.go` and `controllers/podhttpchaos/controller.go`.
  - **Finding:** chaos-daemon starts a background `tproxy` process entering the target pod's network namespace, with iptables redirection. HTTPChaos was not part of the decision-0003 spike.
  - **Consequence:** using HTTPChaos would need a new decision-0012 residue check (a `tproxy` process, iptables rules) with a planted-residue test, plus a kind/macOS spike. **Not adopted at M11A-0.**

### AIOpsLab (`576c3f080`)

- **Q: how is pod kill made observable?**
  - **Path:** `aiopslab/generators/fault/inject_symp.py` (`inject_pod_kill`), `orchestrator/problems/pod_kill/pod_kill.py`.
  - **Finding:** the "pod kill" problem actually injects PodChaos **`pod-failure`** (`mode: one`, `duration: 100s`). The docstring says `pod-kill` is avoided because the controller recreates the pod immediately.
  - **Consequence:** independent support for the M11A-0 finding that a single pod deletion is too transient for a 300-attempt window. **Informative; mechanism choice left to the owner.**
- **Q: how are dependency failures injected?**
  - **Paths:** `aiopslab/generators/fault/inject_otel.py`, `orchestrator/problems/payment_service_failure/`, `image_slow_load/`.
  - **Finding:** through the application's own feature flags (the `flagd-config` ConfigMap).
  - **Consequence:** a fault hook in the application. Decision 0007 keeps the testbed free of fault-only code paths. **Rejected.**
- **Q: does the library cover image-pull and probe faults?**
  - **Finding:** no image-pull or readiness-probe fault was found in `generators/fault/` or `orchestrator/problems/`. `image_slow_load` is a feature flag, not an image pull. Resolution checks are label- or Kubernetes-state-based, for example `scale_pod` checks `available_replicas`.
  - **Consequence:** negative finding. **Informative only.**

### ITBench (`c0309d4ec`)

- **Q: how do the matching faults inject, and what do they alert on?**
  - **Paths:** `library/faults/nonexistent-kubernetes-workload-container-image.yaml`, `misconfigured-kubernetes-workload-container-readiness-probe.yaml`, `insufficient-kubernetes-workload-container-resources.yaml`, `invalid-kubernetes-service-selector.yaml`, and the matching `project/roles/faults/tasks/inject_*.yaml`.
  - **Finding:**
    - **Image:** the image is patched to a wrong image.
    - **Probe:** an `httpGet` readiness probe is patched to port 40, path `/ready`.
    - **Resources:** memory request and limit are both set to `5Mi`, which matches decision 0011's together-rule.
    - **Selector:** one letter `o` is inserted into the selector value at a random index.
    - **No rollout strategy is changed** for any of them.
    - The declared alert is `KubePodNotReady`, a Kubernetes-state alert. The image fault's `expectation` says the workload "will become unable to function", which is not checked against any workload measurement.
  - **Consequence:**
    - **Adopted, structurally:** typo-style selector variants and wrong-port/wrong-path probe variants, as candidate variant shapes for M11A-1.
    - **Rejected:** Kubernetes-state alerts as the symptom. Decision 0016 Rule 3 requires the workload-path steady state to break.
    - **Rejected:** experiment-labelled values such as an image named for the benchmark. They would leak ground truth through `get_deployment` and events.

### k8sgpt (`056e95171`)

- **Q: what operator-visible wording do these faults produce?**
  - **Paths:** `pkg/analyzer/service.go`, `pod.go`, `deployment.go`.
  - **Finding:**
    - "Service has no endpoints, expected label k=v";
    - waiting reasons `CrashLoopBackOff` and `ImagePullBackOff`;
    - `OOMKilled` read from the last termination state;
    - readiness failures read from `Unhealthy` events;
    - "Deployment … has N replicas but M are available".
  - **Consequence:** confirms that the evidence these faults leave is visible through `get_pods`, `get_events` and `get_service` (decision 0023). **Informative only.** No k8sgpt label goes into a SafeOps alert, since alert names stay symptom names (decision 0015).

### toxiproxy (`49299d883`)

- **Q: can it produce HTTP 503, or a latency SafeOps cannot repair?**
  - **Path:** `README.md`, the Toxics section.
  - **Finding:** every toxic is TCP-level: latency, down, bandwidth, slow_close, timeout, reset_peer, slicer, limit_data, packet_loss. None writes an HTTP status. As a sidecar it changes the testbed's pod template, and its toxics are in-memory proxy state that a pod restart clears.
  - **Consequence:** it can't implement `upstream-dependency-503`. As a `network-latency` fallback it would be repairable by `restart_deployment`. **Rejected for both.**

### holmesgpt (`2154132de`)

- No M11A-0 question needed it. Not read.

## Milestone 12B: Gate-v1 evidence requirements and conflict rules (2026-12-07)

Read for decision 0043 §2 (0042 §18 item 9) by the M12B owner review, from the same pinned clones as above: holmesgpt `2154132de` and k8sgpt `056e95171` (0043 writes it `056e951`). Recorded here at M12C, from the lessons 0043 §2 froze; M12C read nothing under `reference/`.

**Files read:** HolmesGPT's investigation prompt (`holmes/plugins/prompts/generic_ask.jinja2`) and deployment-verification guide (`docs/operator/deployment-verification.md`); k8sgpt's `deployment`, `service`, `pod` and `configmap` analyzers (under `pkg/analyzer/`, as 0043 §2 names them).

**What these sources are.** Outside-system design evidence for what a careful Kubernetes/SRE diagnostic workflow observes before remediation, rollback included. They inform design reasoning only. They override no frozen SafeOps contract, were not used against any outcome, and do not experimentally validate SafeOps.

| Lesson | Source | Adopted? | SafeOps consequence |
|---|---|---|---|
| Know exactly what changed between the old and new version, then compare before and after | HolmesGPT deployment verification (`{{ .old.image }}` / `{{ .new.image }}`) | **Adopted** | `rollback_reverts_observed_change` (0043 §5): a rollback must revert an observed container-template change |
| Coincidence in time is not causation | HolmesGPT investigation prompt | **Adopted** | no timing proxy (`created_at`, alert timing) for `failure_correlated_with_current_revision`, a declared, structurally unobservable proposition (0043 §4) |
| If you did not check, say you did not check | HolmesGPT investigation prompt | **Adopted** | the unobservable proposition is part of no support set (0043 §4); the conflict rule's TRUE and UNKNOWN stay distinct in reporting (0043 §7) |
| Walk the ownership chain and check the Service in front of the workload | HolmesGPT investigation prompt | **Adopted** | topology owner binding (`owner_deployment`, `owner_service`) for the conflict rule (0043 §7, §8) |
| A Service with no endpoints while its selector names labels is a misconfiguration signal | k8sgpt `service.go` | **Adopted, adapted** | the rule compares two stored structured observations (owner workload fully ready, owner Service with no ready endpoint); it never reads selector-to-pod labels, which SafeOps's tools don't expose |
| Spec replicas versus ready replicas mismatch | k8sgpt `deployment.go` | **Rejected for conflict rules** | a symptom, not a contradiction between two observations |
| Natural-language explanation; free-text event and log messages | k8sgpt, HolmesGPT | **Rejected** | design Rule 9: no LLM and no free-text interpretation in any feature |
