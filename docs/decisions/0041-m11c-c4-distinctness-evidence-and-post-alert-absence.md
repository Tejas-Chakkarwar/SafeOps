# 0041 — M11C C4 §12: evidence completeness, post-alert absence and stop classification

**Status:** Accepted — owner-confirmed after independent review (2026-12-05), as amended by the 2026-12-05 amendment and clarified by the 2026-12-06 amendment at the end. The owner (Tejas Chakkarwar) selected the policy direction on 2026-12-05 (option (a), the alert anchor of §8) and confirmed §1–§20 subject to those amendments. §1–§20 are the reviewed draft record, kept as written. Repair history: initial implementation `f8e6054` (exact-SHA CI 47581776905, success), whose independent review found a follower-coverage gap and a gating cross-clock finalization check; review fixes and final independently reviewed implementation `8df475c` (exact-SHA CI 47696991694, success). Both implementation commits were pushed before their independent review; the reviews were completed afterwards, on 2026-12-06. The repair is implemented and independently reviewed. A live run under this decision has since completed successfully (2026-12-06), on surface `b25eb25e39f777fa6f594ea988b61dbce926be69` and infrastructure `sha256:20bb02080df24ebac4474cd51d60c0c8062ba504f94e0e0e819bd858cb5e80bf`. The historical C4 stop (`gates/a670d5a7-42f8-47c2-918d-b19f3526be40.json`, `fault_failure`) is preserved exactly as written; owner review `5f02d218-1f52-4cfd-9e97-b3cc751d447a` released it for one new run. New C4 family run `14097684-b4f6-42ea-b35d-cbae9f345cfb`: all five network-latency seeds complete and in the delayed class, all five upstream-dependency-failure seeds complete and in the unavailable class, §12 gate `66deb986-7084-42a3-85c7-9ecbc6f798b2` PASS with all six conditions holding, db-pool calibration `48d94099-70b8-454d-8fa8-a5d071609772` PASS, and all five db-pool-exhaustion seeds PASS. C4 is qualified and M11C qualification is complete; M11D has not started. Since: M11D has completed. The one provider-backed V4 smoke, attempt `147dfab6-0f85-49f6-b59c-5334031620a8`, succeeded on 2026-12-07 UTC on surface `720c83e`, with C1–C4 still qualified. The independent M11D closure review accepted M11D, and Milestone 11 closed at `2d78da4` (exact-SHA CI 47764956679 green).

**What it changes:** how C4's 0033 §12 gate obtains and classifies the orders database-failure evidence for `network-latency` and `upstream-dependency-failure`, how an incomplete evidence read is classified, and what the qualification bundle stores for it. It narrowly supersedes the owner-confirmed 0039 §5.4 for C4's network-latency onset handling (§11). It changes nothing else: not the catalog, a target, a variant, a magnitude, a seed, `k`, the common verification and alert contract, the agent-facing tools, the testbed, the workload, the §13 db-pool gates, the §20.2 items, the §20.3 invalidation table or §21's change control. Decisions 0033–0040 and the design are not edited.

**Design refs:** §11.3 (the bounded log tool), §15 Rules 1, 8 and 12. **Decisions:** 0009, 0023 (§16), 0033 (§4–§5, §12, §20, §21, §A4), 0039 (§1, §2, §5 and its 2026-12-04 amendment).

**This is a post-observation methodology amendment.** §5 and §14 say exactly what was observed before the rule was chosen. The rule was not predeclared.

## 1. Trigger

M11C C4 family run `d09d70db-a043-4547-9357-49c6f7d08308` (commit `c455190`, infrastructure `sha256:20bb0208…5e80bf`, preflight `38eecfbc-a1e7-4134-a2cc-c542e5843ec7`) passed network-latency seeds 0–4 and upstream-dependency-failure seeds 0–4. Its §12 gate `gates/a670d5a7-42f8-47c2-918d-b19f3526be40.json` then recorded `fault_failure`: conditions 3 and 6 did not hold, and 1, 2, 4 and 5 did. No calibration and no db-pool seed ran. C1–C3 are qualified (family runs `2a6271ae…`, `35a5aec0…`, `82406f58…`).

Every network bundle stored `postgres_ready_endpoints` 1, gateway timeout lines > 0, `database_failure_lines` 0 and `orders_complete` false. The current `delayed()` requires `orders_complete is True`, so no network seed was in the delayed class.

## 2. The historical result is preserved

The C4 gate record, its `fault_failure` label, the ten bundles and the family run stay exactly as written (immutable evidence; CLAUDE.md "Run records are immutable"). Nothing in this decision rewrites, annotates in place, or reinterprets them as qualification evidence. The owner's `qualify-review` record (§17) explains the historical stop; it does not change it.

## 3. Diagnostic provenance

Two diagnostics ran after the stop, both at `c455190`, neither a qualification run:

1. **Read-only diagnosis (2026-12-05).** The stored evidence showed absence unproven, not failures observed. Healthy idle and healthy loaded (10 rps) reads of the same production `get_logs` calls over a 90 s window were complete with zero matched lines. The historical pods' logs were unrecoverable: the reset recreates the app tier every seed.
2. **One owner-authorized diagnostic injection (2026-12-05, "C4 §12 — owner-authorized single diagnostic injection", Tejas Chakkarwar).** Exactly one `network-latency` seed-0 injection through the production `FaultInjector`, under the qualification workload lifecycle (`not_before` before `start_workload()`, steady state w157 300/300, then injection at 20:02:30.869Z), with continuous bounded `kubectl logs -f --timestamps` captures of both orders pods through the `safeops-reader` identity, and the production reads at +44.1 s. Production `clear()`, `safeops reset` and `safeops verify` (CLEAN) followed. No pod restarted, neither capture approached its 20,000,000-byte bound, qualification state, persistent state (`data/qualification`, `data/runs`, `.safeops`) and the infrastructure id were unchanged.

**Evidence status.** The diagnostic is owner-controlled diagnostic evidence, never qualification evidence. It is archived outside the repository at `~/SafeOps-backups/m11c-c4-diagnostic-both-20261205.tgz`, SHA-256 `1defc09f4a4c6c032d7b76d1573d2dbd44b240bbf42631efb8a1d705c5644705` (16 files: both raw captures, both production read results, the run record, the analysis, the console, reset, verify, status and state snapshots, and the two scripts). An off-laptop copy is still the owner's to make. The archive is never inserted into a qualification bundle.

**What it does not prove.** It reproduced the historical summary pattern exactly, but it is one injection. It does not prove that each of the five historical network seeds contained onset database failures.

## 4. Observed: traceback overflow

At +44.1 s the production `get_logs("orders", 60, "error", 200)` returned 200 lines, `matched_count` 2000, `truncated` true, `scan_limited` true, `database_failure_lines` 0 in the returned lines. All 200 returned lines were unleveled.

The continuous capture shows why. Each request the gateway abandons (its 800 ms timeout against the 450 ms postgres delay) leaves orders writing its response to a closed socket. `socketserver` prints a roughly 23-line unleveled traceback ending in `BrokenPipeError` (434 of 437; one `ConnectionResetError`; two cut at capture end). That is about 200–345 lines per second across the two pods from +2 s on. `line_level()` returns `None` for these lines, so every severity keeps them. Each stream exceeded the 1000-line raw scan (`LOG_SCAN_LINES`), whose newest 1000 began at +34 s and +37 s, and the 2000 matched lines exceeded the 200-line cap (`MAX_LOG_LINES`).

## 5. Observed: onset database failures

The capture contains 53 `database connection pool exhausted` lines (24 and 29 per pod), the first at +2.669 s, the last in the +17 s second, none from +18 s to the read. No `database error` line. Every one was older than each stream's newest 1000 lines, so the production read could not see them.

Historically the common `WorkloadDegradation` alert fired about +32 s after injection (31.5–33.5 s across the five stored network seeds), and the §12 read came about 11–13 s after it (the stored settle times are 10.7–10.9 s, plus attribution and the alert build). The diagnostic built no alert; its read at +44.1 s sat where the historical read did.

## 6. Defect 1: the bounded agent view cannot prove the absence

C4 §12 cannot reliably prove the network-latency absence proposition through the agent-facing `get_logs("orders", 60, "error", 200)`. The fault itself generates enough retained, unleveled client-disconnect output to exceed both the per-stream 1000-line scan and the 200-line result, while hiding older relevant lines. The historical `orders_complete = false` was an evidence-completeness failure, not evidence that database failures had been observed in the returned result. This is a qualification-harness evidence defect.

The agent-facing tool is not the defect and is not changed: its schema, its 200-line result limit, its 1000-line scan, its level filtering, its retention of unleveled lines (decision 0023: "dropping possible error evidence is worse than showing noise"), and everything provider-visible stay as they are. The testbed's logging, including the BrokenPipe tracebacks, is part of what the catalog measures and is not changed.

## 7. Defect 2: incomplete evidence became FAULT_FAILURE

At `c455190`, `harness.evaluate_distinctness`'s `delayed()` requires `e.get("orders_complete") is True`; condition 3 requires every network seed `delayed()`, condition 6 requires no network seed `not delayed`; `distinctness_gate` maps any condition that doesn't hold to `OutcomeClass.FAULT_FAILURE`. So the gate classified an inability to prove absence, caused only by incomplete evidence, as `FAULT_FAILURE`.

That conflicts with decision 0039 §1 ("A qualification verdict that couldn't be read is an ENVIRONMENT_STOP (`infrastructure_failure`), never evidence against the fault") and the owner-confirmed 0039 §5.1 ("FAULT_FAILURE is reserved for a frozen condition that fails after its evidence was obtained and is valid for evaluation. An infrastructure or evidence-read failure is never a FAULT_FAILURE."). This defect is independent of Defect 1. The historical label stays; the review record (§17) names the mismatch.

## 8. Decision: the network-latency delayed class is alert-anchored

For C4 §12 `network-latency` only, the database-failure absence is gated over

> **[`WorkloadDegradation.fired_at`, distinctness read time]**

using that seed's own emitted alert `fired_at`. No numeric delay, grace period or learned duration is introduced. The boundary is the existing common protocol event: the moment the qualification protocol's single degradation alert fires for every fault (0033 §4–§5).

A network seed is in the **delayed** class only if, over complete evidence (§9–§10):
- postgres keeps at least one ready endpoint (the existing `postgres_ready_endpoints >= 1` predicate);
- gateway `orders unreachable` with `timeout=True` is present (the existing predicate);
- **zero** qualifying database-failure lines (`database error`, `database connection pool exhausted`; protocol's `DATABASE_FAILURE_MESSAGES`) are timestamped at or after `fired_at`, through the read.

Consequences:
- **Pre-alert failures are onset evidence.** Failures after injection and strictly before `fired_at` are stored and reported, and do not by themselves fail the delayed class. They are not erased.
- **Post-alert failures are contrary evidence.** One or more at or after `fired_at`, over complete evidence, means the seed is not delayed. That is a genuine finding, evaluated by the gate as today.
- **Incomplete evidence is never absence and never FAULT_FAILURE** (§10).

**Why the alert, and why it is not the observed +17 s.** The last observed onset failure was in the +17 s second; a rule of "ignore the first 18 s" would be a threshold fitted to one observation, exactly what 0033 §12 forbids ("No post-hoc numerical timing threshold"). `fired_at` existed before any of this data, is the same boundary for every fault, and is when the protocol declares the incident to be under way; the agent's own evidence surface opens there. Its placement relative to the observed onset (about +32 s versus +17 s) is a property of the existing protocol, not a choice tuned to the data. That the owner chose this boundary after seeing the data is disclosed (§14).

**Short absence interval, accepted.** Because 0039 §5.2 reads the evidence once, shortly after the alert, the gated interval is short: about 11–13 s in the historical lifecycle, varying by seed. It is not the former 60-minute-capped look-back and it does not prove absence over the fault's whole lifetime. The owner accepts this semantics. Every new bundle stores the interval's start, end and duration (§12), so it is never hidden.

## 9. Decision: one qualification-only raw collector for both classes

A qualification-only orders evidence collector replaces the bounded agent read as the §12 orders evidence. It lives under `safeops/experiment/qualification/` (behind the information wall), is never an agent tool, and never changes `safeops/tools` semantics. It reads at the existing 0039 §5.2 observation point (once, after the alert, fault live, before remediation), through the existing `safeops-reader` identity and the bound qualification `ToolContext`/`Kubectl(cluster, Phase.READER)`.

**The same collector feeds both classes.** `delayed()` (network-latency) and `unavailable()` (upstream-dependency-failure) are derived from the same collector output, never one from raw evidence and the other from the agent view.

**What it reads.** Every orders container instance that could have logged inside the required interval, without the agent's newest-1000 projection, 200-line result or level filter. It needs only enough to identify and timestamp the two predeclared database-failure messages and to prove coverage; it may count lines by `line_level()` category for the record.

**Required interval.** One interval for both faults: from the seed's existing distinctness window start (the harness's `not_before`, set before `start_workload()`) through the read. The network gate uses its post-alert sub-interval; upstream uses the whole interval (§13). Coverage of the whole interval is required for both, so onset evidence is always complete too.

**Bounded.** A byte bound of **20,000,000 bytes per container instance** is adopted, unless the repair finds a stronger already-approved bound. It is a safety and resource bound, not a scientific threshold. It was informed by the diagnostic's collection mechanism; the observed diagnostic streams were about 0.4 MB per pod. A bound hit makes the evidence incomplete: never absence, never FAULT_FAILURE.

## 10. Decision: completeness is proven, or the seed stops before the gate

The collector fails closed if it cannot prove the required interval was fully covered for every required instance:

- **Byte bound.** `kubectl logs --limit-bytes=N` truncates silently. The collector requests the bound plus one byte and treats receiving more than the bound as a hit. The repair verifies kubectl's actual `--limit-bytes` semantics (with `--timestamps`) before relying on them.
- **Log rotation.** `kubectl logs` serves only what the kubelet still retains. Coverage of the interval start must be shown. The default form is "oldest retained record at or before the interval start". Because a healthy orders container can be silent, an equivalent proof is acceptable: that the retained stream begins at the container instance's start (verified against the instance's `startedAt`) and that instance started before the interval. The repair verifies the kind kubelet's rotation behavior and chooses one proof; a stream whose coverage can't be shown is incomplete.
- **Restarts.** If a required container restarted inside the interval, both the current and the previous instance are read (`--previous` or the repository-consistent equivalent). An unrecoverable previous instance is incomplete.
- **Pod identity.** Pod name, pod UID and container identity are recorded. A required pod replaced inside the interval, whose logs can't be read, is incomplete.
- **Reader or API failure.** Unchanged: `InspectionUnavailable` → ENVIRONMENT_STOP, cause `infrastructure_failure` (the existing `_inspect` mapping).
- **Timestamps.** Records without a valid timestamp, or coverage that can't be established from timestamps, are incomplete.

**Classification of incompleteness.** An incomplete collector raises the existing `InspectionUnavailable` from inside `_inspect`, so the seed stops as **ENVIRONMENT_STOP, cause `infrastructure_failure`**, with a detail naming the §12 coverage failure. This is the existing evidence-read stop class (0039 §1, the `ENVIRONMENT_CAUSES` set); no new runtime class is invented. The check happens at seed inspection, before any bundle reaches `evaluate_distinctness`. The gate never receives an evidence object whose only sign of missing proof is a completeness flag. As defense in depth, a gate handed dependency evidence not marked complete is a HARNESS_DEFECT (`harness_exception`), never FAULT_FAILURE. Whatever the collector did read, including any positive database-failure lines, is preserved in the stopped seed's bundle where the schema permits.

## 11. Narrow supersession of 0039 §5.4

**This reverses an intent the owner confirmed before live data.** 0039 §5's reading 4 and the 2026-12-04 amendment's §5.4 ("§12 log markers: confirmed as written") say: presence or absence of the markers "with no count threshold and no timing threshold"; a database-failure marker in a network-latency seed means the condition doesn't qualify automatically and the family stops for owner review; "no 'first N seconds', no 'first M messages', no 'recovered within X seconds'"; and "A harmless onset transient may therefore stop for owner review instead of being accepted. That conservative false stop is intended."

Decision 0041 narrowly reverses that policy for C4 §12 network-latency classification only. The common `WorkloadDegradation.fired_at` event now partitions onset evidence from the post-alert absence interval. This supersedes, for that classification:
- §5.4's "no timing threshold" clause, to the extent it prohibited any temporal partition: 0041 introduces a timing-based classification boundary, though no numeric duration;
- its "no first N seconds" intent, to the extent that clause prohibited any temporal onset partition: 0041 adds none of the listed numeric rules, but it does partition by time;
- its routing of a pre-alert onset transient to owner review, and the stated pre-live intent that such a conservative false stop is accepted.

Unchanged: "no count threshold" (the rule is still zero versus non-zero, presence versus absence); the presence-based upstream class; owner review for any genuine collapse (0033 §12's collapse path); every other 0039 resolution; all other faults and families. 0039's text is not edited; this decision supersedes it in part.

## 12. Auditability contract for new C4 dependency evidence

**Confirmed qualification auditability gap.** The historical C4 bundles stored `orders_complete` but not enough of the read behind it to reconstruct why it was false once the source pod logs disappeared. That is a gap in the qualification evidence contract, newly identified here; this decision does not claim CLAUDE.md's run-record evidence-consistency invariant already required those fields.

**New requirement.** New network-latency and upstream-dependency-failure bundles store enough to recompute, without live logs: the collector's completeness, the network pre-alert and post-alert failure partition, the network delayed classification, the upstream failure presence and the upstream unavailable classification. The repair chooses field names by repository convention and avoids redundancy, but considers at least:
- the interval: start (`not_before`), injection time, `fired_at` where applicable, the read time (end), and the absence-interval duration;
- per container instance: pod name, pod UID, container, current or previous instance, bytes read, raw record count, bound hit, any read error, oldest and newest timestamps covered, and whether start and end coverage are shown;
- aggregate counts by `line_level()` category (error, warn, info, unleveled);
- database-failure events: message, timestamp, pod and instance, as counts per partition plus a bounded list of examples (0039 §2: a count plus at most 20 examples; a verdict never depends on how many examples were kept), with each partition's first and last timestamps;
- the derived values (pre-alert count, post-alert count, upstream count, collector complete, class), validated against the stored evidence beside them in the bundle validator, with negative and mutation tests that reject contradictions, in the same change.

`matched_count`, `truncated` and `scan_limited` alone are not sufficient: they would have shown the bounded read overflowed, not that the overflow was traceback volume, nor that 53 onset failures had been displaced. They may remain as context if the legacy bounded read is still recorded.

The bundle shape change follows repository versioning: new bundles carry a new bundle version, and version-1 bundles stay readable and are never rewritten.

## 13. Upstream uses the same collector, and stops when incomplete

For `upstream-dependency-failure`, `unavailable()` uses presence of a qualifying database-failure line anywhere in the collector's whole required interval (from `not_before` through the read), plus the existing `postgres_ready_endpoints == 0`. There is no alert-anchor exclusion: the anchor belongs to the network absence rule only.

**Deliberate conservative rule for incomplete upstream evidence.** If the upstream collector observed one or more real qualifying failure lines but cannot prove complete coverage of the interval, the seed stops through §10's ENVIRONMENT_STOP (`infrastructure_failure`) anyway. That is deliberate. The observed lines are real and are preserved in the stopped bundle; they are not considered invalid. C4 §12's repaired contract requires one complete, auditable collector result for both diagnostic classes, and classification does not proceed on incomplete coverage. A reviewer should not read this as an accidental false negative.

## 14. Clock domains

`fired_at` comes from the harness host clock (the injector's `wall_clock()` when it read the closed verification window). Log timestamps come from the kubelet and container runtime inside the Docker Desktop VM. The reader already compares host-derived boundaries with those timestamps (`tools/kube.py` `_window`, `--since-time`, `ctx.not_before`); 0041's partition relies on the same assumption, which is hereby named: **the host and kubelet clocks are aligned closely enough for the classification.** The repository has no clock-skew bound or check today.

The unsafe direction is a kubelet clock behind the host: a real post-alert failure would then carry a timestamp before `fired_at` and be counted as onset. The repair stores the host-side times (`not_before`, injection, `fired_at`, read) and the observed log timestamps beside them, so a reviewer can inspect the ordering. It also fails closed on an ordering contradiction the evidence itself can show, without introducing a numeric skew threshold. Candidates are a qualifying database-failure line timestamped before injection, and a log record timestamped after the host read time. No clock-synchronization subsystem is introduced.

## 15. Explicit non-changes

Rejected as the repair, because the evidence does not require them: raising the agent `get_logs` limits; changing its filtering; dropping unleveled lines from the agent tool; suppressing BrokenPipe tracebacks in the testbed; changing the gateway timeout; changing the network-latency magnitude; changing the workload rate; changing the common `failed_attempt_rate` alert; introducing any numeric per-fault timing threshold; dropping network-latency or upstream-dependency-failure from the catalog. The gateway presence read (`get_logs("gateway", 60, "warn", 200)`) stays: presence needs no complete read.

## 16. Frozen invalidation consequence

By `safeops/experiment/qualification/invalidation.py` at `c455190` (evaluated read-only):
- **This decision and the CLAUDE.md status update** (`docs/*`, `CLAUDE.md`: §A1 "code M11C never exercised") invalidate no family. C1–C3 stay qualified; C4 stays stopped.
- **The repair** (`safeops/experiment/qualification/*`, a shared surface; likewise `safeops/tools/*`, `testbed/*`) invalidates C1, C2, C3 and C4 mechanically. Call-site narrowness (only C4's §12 consumes the evidence) does not override the frozen classifier.

`family_state` checks a stop before invalidation, so after the repair commit C4 stays **stopped** until an owner review record names its stop; C1–C3 become **invalidated** and can requalify before C4's review (each family needs only the earlier families qualified on the current commit).

## 17. Historical C4 review and the requalification order

`safeops qualify-review` takes `--family`, `--stop` (the stopped evidence's relative path, exactly as `qualify-status` prints it), `--note`, and an optional `--requalify`. It records `commit_sha` from HEAD at review time. `--requalify` is not needed: the shared-path invalidation already covers C1–C3. The review is recorded after the repair commit, so it carries the repair's SHA.

Order:
1. Independently review this decision; the owner confirms it; commit it.
2. Implement the repair; independent review; commit it.
3. Push after the fresh-clone `make test`, lint, the repository policy check and exact-SHA CI.
4. `safeops qualify-preflight` on the repair commit.
5. `safeops qualify --family C1`, then C2, then C3, each a new family run.
6. `safeops qualify-review --family C4 --stop gates/a670d5a7-42f8-47c2-918d-b19f3526be40.json --note "<names decision 0041 and the repair SHA; the historical fault_failure stands; incomplete evidence was misclassified (0039 §1, §5.1)>"`.
7. `safeops qualify --family C4`, a new family run.

The historical C4 `fault_failure` remains. The new runs test the amended rule prospectively.

## 18. Post-observation disclosure

- C4 §12's methodology was frozen before live qualification. 0039 §5.4 explicitly rejected timing-based onset partitioning and accepted conservative false stops.
- C4 stopped under that methodology. No historical result is rewritten.
- A separate owner-authorized diagnostic injection ran only after the stop. It reproduced the historical summary and exposed traceback overflow and transient early pool-exhaustion failures. The analysis also showed that incomplete evidence was being turned into `FAULT_FAILURE`, contrary to 0039 §1 and §5.1.
- The alert anchor was selected after that observation. It was selected because it is an already-existing protocol boundary, not a cutoff fitted to the observed +17 s.
- The resulting absence interval is short, about 11–13 s in the historical lifecycle, and the owner accepts it.
- The repair is invalidated and requalified through the frozen machinery, and the new runs test the rule prospectively.

## 19. Implementation acceptance criteria

1. **Collector:** qualification-only; one collector feeds both `delayed()` and `unavailable()`; agent `get_logs` byte-for-byte unchanged; `safeops-reader` identity; byte-bounded with explicit bound-plus-one detection; rotation coverage shown or incomplete; restarts read current and previous instances or are incomplete; pod and container identity recorded; reader/API failures keep the ENVIRONMENT_STOP mapping; incomplete evidence never classified as absence or presence.
2. **Network, over complete evidence:** pre-alert failures only and none at or after `fired_at` → eligible for delayed (the endpoint and gateway predicates still required); one or more at or after `fired_at` → not delayed; incomplete → seed stop, never FAULT_FAILURE.
3. **Upstream:** presence in the whole interval with zero endpoints → unavailable; no presence → not unavailable; incomplete, even with positive lines → seed stop (§13, deliberate), the lines preserved.
4. **Auditability:** the bundle alone reproduces the interval, coverage, completeness, the network partition, upstream presence and the class, and the validator rejects contradictions.
5. **Clock:** the assumption is documented in code and tests, both clocks' times are stored, and an ordering contradiction stops the seed.
6. **History:** old bundles are never rewritten and stay readable; the new bundle version is validated; the frozen classifier governs.
7. **Documentation:** the docstrings that state the superseded rule are updated (`harness.evaluate_distinctness`: "Presence and absence of the predeclared evidence only: no timing threshold, no count threshold."; `inspect.distinctness_evidence`: "the gate reads presence only, never a count or a time threshold").
8. **Offline tests, at least:** thousands of unleveled traceback lines with zero failures; onset-only failures before the alert; a failure exactly at `fired_at`; a failure just after; onset failures plus a traceback flood; upstream failures through the same collector; upstream positive lines with an incomplete collector → the deliberate stop; a byte-bound hit; silent `--limit-bytes` truncation detected; rotation (oldest retained after the required start); a restart with a recoverable previous instance; a restart with an unrecoverable one; a missing or unreadable stream; reader/API `InspectionUnavailable` keeps ENVIRONMENT_STOP; an incomplete collector never reaches the gate as FAULT_FAILURE; agent `get_logs` unchanged; historical bundles readable and unchanged; a bundle whose derived classification contradicts its stored evidence rejected. Mutants for the new logic per repository practice; the information-wall tests still pass.

## 20. Open for review

The independent review should confirm in particular: the alert anchor and its disclosure (§8, §18); the 0039 §5.4 supersession's exact extent (§11); ENVIRONMENT_STOP `infrastructure_failure` as the incompleteness mapping (§10); the whole-interval coverage requirement for both faults (§9); the deliberate upstream rule (§13); the 20,000,000-byte bound (§9); and the clock-ordering checks (§14).

## Amendment, 2026-12-05: independent review and owner confirmation

The owner (Tejas Chakkarwar) completed the independent review of §1–§20 on 2026-12-05 and confirms them, subject to this amendment. §1–§20 above are kept as written, as the independently reviewed draft record. This amendment is authoritative where it narrows, replaces or clarifies the provisions it names. It is part of the same **post-observation methodology amendment**: nothing here was predeclared.

**Unchanged by this amendment:** the network absence anchor (`WorkloadDegradation.fired_at`); no numeric onset grace period; pre-alert network failures preserved but not gating by themselves; post-alert network failures fail `delayed()`; upstream on the same collector, with no alert exclusion and presence over its whole interval; an incomplete collector is an evidence/infrastructure stop, never FAULT_FAILURE because evidence is incomplete; agent-facing `get_logs` and the testbed's logging unchanged.

### A1. One continuous acquisition session replaces the retrospective read

Supersedes §9's acquisition semantics ("reads at the existing 0039 §5.2 observation point (once, after the alert …)") and §10's acquisition-side coverage rules. For each NETWORK and UPSTREAM seed, the §12 orders evidence comes from **one qualification-only, continuous, bounded acquisition session**:

1. `not_before` is established (unchanged: `_measure`, immediately before `start_workload()`).
2. One follower per required orders container instance starts with `kubectl logs -f --timestamps --since-time=<not_before>` (semantics; the production `safeops-reader` identity and context), and is confirmed started.
3. `start_workload()`, the warm-up and steady state, injection, fault verification and the common alert follow, with the followers running throughout.
4. At the existing single post-alert distinctness point (`_inspect`), one immutable host-side `decision_read_time` is captured. It is the seed's scientific evidence cutoff: records timestamped at or before it belong to the session; later records are never scientific evidence and may only show follower progress during the drain.
5. The whole-interval continuity audit (A4) runs, with a bounded drain (A5) if records are in flight.
6. The collector is finalized, and its evidence is interpreted and admitted to the bundle exactly once.

No second scientific observation, no seed retry, no alternate sample and no post-hoc choice among reads. The collector stays qualification-only: `safeops-reader`, the production cluster configuration, every required orders instance, timestamps, bounded, never an agent tool, and no change to `get_logs` or the testbed.

### A2. The startup race is closed

Each follower starts with `--since-time=<not_before>`, so records written between `not_before` and the follower attaching are recovered from what the kubelet still retains. The followers are established before `start_workload()` is called, and the implementation makes this testable, not dependent on wall-clock luck. If startup can't establish coverage from `not_before`: `InspectionUnavailable` → ENVIRONMENT_STOP / `infrastructure_failure`, and no classification runs on incomplete startup evidence.

### A3. `startedAt` does not prove retention

Supersedes §10's "equivalent proof … that the retained stream begins at the container instance's start (verified against the instance's `startedAt`)". `startedAt` proves a container's existence and lifecycle, not that every historical record was retained. From `startedAt` alone, a retrospective read can't tell true silence from older records the kubelet rotated away. **`startedAt` alone never establishes complete coverage**; it stays as lifecycle and identity metadata. Continuous acquisition is the primary protection against rotation: once the collector has consumed a record, a later rotation can't remove it from the evidence.

### A4. Whole-interval continuity audit at finalization

A follower can lag, stall while alive, skip a middle chunk and then resume (so its newest timestamp looks recent), terminate, or lose history across rotation or a restart. A suffix-only check misses the middle-chunk case. So finalization audits the **whole** interval:

- **One bounded retrospective continuity read per required instance**, covering `not_before` → `decision_read_time`, through the same reader identity, with timestamps, deterministic duplicate handling and the same safety bound (A7). It is a completeness audit of the one acquisition session. It is not a second scientific observation, a retry, a replacement or better sample, or a choice between evidence sets.
- **Retention requirement.** Continuity can be checked only if (a) the retained log reaches back at least as far as the follower's first captured record for that instance, or (b) the follower capture and the retained interval are both empty (a quiet stream; no artificial log activity is required). If the follower captured records but the retained log begins later, rotation or history loss prevents the comparison: collector incomplete → `InspectionUnavailable` → ENVIRONMENT_STOP / `infrastructure_failure`. That is never taken as proof the follower was right.
- **Full match.** After the drain (A5), every retained record timestamped at or before `decision_read_time` must be represented in the follower capture. Any missing record is an unobserved gap → `InspectionUnavailable` → ENVIRONMENT_STOP. This catches a middle-chunk skip.
- **Never merged.** Records found only in the retrospective read are never merged into the scientific evidence to continue classification. The audit diagnoses incompleteness; it doesn't repair the acquisition.
- **No silence threshold.** Nothing of the form "no logs for N seconds → stalled". Application log presence or absence over a wall-clock duration never decides completeness.
- **Deliberately conservative.** Rotation that removes enough retained history to block the comparison stops the seed even if the follower was in fact complete. The diagnostic saw sub-megabyte streams per pod, far below kubelet rotation scale, but this decision doesn't assume rotation can't happen, and that volume is not a threshold.

### A5. Bounded drain for records in flight

Under load the follower can trail the log by its delivery latency, so records written just before `decision_read_time` may already be in the retrospective view but not yet delivered. They are records in flight, not automatically gaps.

- **Quiet stream.** If the follower capture has no relevant records and the retrospective read has none through `decision_read_time`, no drain is needed, and no post-boundary record is required to show progress. The stream may finalize complete if every other condition holds.
- **Busy stream.** If the retrospective read has records at or before `decision_read_time` not yet in the follower capture, the same, already running follower keeps being consumed until either every such record is represented (with progress past the boundary shown by a later timestamped record where applicable), or a bounded operational drain wait expires. Records the follower delivers during the drain timestamped at or before `decision_read_time` belong to the original session; later ones only show progress.
- **After the drain**, the full-match comparison (A4) is finalized. Any retained record still missing → `InspectionUnavailable` → ENVIRONMENT_STOP; it is never merged and classified.
- **The drain bound is operational.** It is a resource bound for finalization, chosen in the implementation with an operational rationale and never tuned to make C4 pass. It is explicit, applied uniformly, tested and recorded in the collector and bundle metadata. Its only expiry outcome is collector incomplete → `InspectionUnavailable` → ENVIRONMENT_STOP / `infrastructure_failure`. It can never decide presence, absence, `delayed`, `unavailable`, PASS or FAULT_FAILURE.
- **Why this isn't the prohibited silence threshold.** A4's prohibition covers classification rules such as "quiet for N seconds → stalled". The drain bound defines no onset, doesn't change the evidence interval, doesn't decide presence or absence, can't make a seed pass, and only ever stops the seed for review.

### A6. Restarts, replacement and follower termination

§10's fail-closed intent stands, read under continuous acquisition plus the whole-interval audit:
- **Restart:** keep every consumed record; detect the restart; follow the new current instance; use `--previous` only as read-only gap recovery; record the instance transition; run the audit per instance. If continuity can't be shown → ENVIRONMENT_STOP. A restart isn't a fault-science failure.
- **Pod replacement:** keep the old pod's captured evidence; discover and follow the new matching pod in the same collector; record old and new UIDs; establish continuity, with the retrospective comparison where the retained log allows. An unprovable gap → ENVIRONMENT_STOP, never FAULT_FAILURE.
- **Follower termination:** keep existing evidence; only repository-approved, bounded, read-only recovery; no seed rerun and no more favorable sample. An unrecoverable gap → ENVIRONMENT_STOP.

### A7. Byte bound on the continuity read

The retrospective continuity read uses the same 20,000,000-byte bound per required instance (§9). `--limit-bytes` can truncate without a flag, so the implementation verifies kubectl's actual behavior and detects a bound hit explicitly (for example by requesting the bound plus one byte, if verified correct). A continuity read that can't be shown below the bound → collector incomplete → ENVIRONMENT_STOP. Never absence, never FAULT_FAILURE.

### A8. Narrow supersession of 0039 §5.2

0041 already narrowly reverses part of 0039 §5.4 (§11). It also narrowly supersedes 0039 §5.2's literal requirement that this evidence acquisition itself begin only after the alert, **for the C4 dependency-orders collector only**. One deterministic read-only acquisition session begins at `not_before`, before the workload starts, and stays active through the fault. The evidence is finalized, interpreted and admitted to the qualification bundle exactly once, at the existing post-alert distinctness point. The whole-interval continuity read and the bounded drain test the completeness of that same session; they are not second scientific observations, replacement samples, retries or choices among samples. Records found only retrospectively are never merged into the primary evidence to salvage a classification. All other §5.2 evidence and timing is unchanged. This is a post-observation methodology amendment.

### A9. The scientific rules are unchanged

Acquisition, the audit and the drain change none of the selected rules. Network, over complete evidence: postgres ready endpoints ≥ 1; gateway timeout evidence present; zero qualifying database failures timestamped at or after `WorkloadDegradation.fired_at`, through `decision_read_time`. Pre-alert failures are preserved and don't fail `delayed` by themselves; post-alert failures do. No numeric grace period. Upstream: the same collector, no alert partition, presence over `not_before` → `decision_read_time`, endpoints == 0. A qualifying failure seen in partial upstream evidence stays true positive evidence, and classification still stops when the collector is incomplete (§13, deliberate).

### A10. A gate fallback writes no gate record

Supersedes §10's "a gate handed dependency evidence not marked complete is a HARNESS_DEFECT (`harness_exception`), never FAULT_FAILURE", which `DistinctnessGateRecord` can't represent: its validator accepts only PASS and FAULT_FAILURE ("the gate passes or fails (collapse goes to owner review)"). That schema is not changed.
- **Normal flow:** collector incomplete → `InspectionUnavailable` during seed inspection → ENVIRONMENT_STOP / `infrastructure_failure`. The gate never evaluates that evidence.
- **Defense in depth:** if `distinctness_gate` is handed dependency evidence not marked complete, it raises the repository's harness stop (`_harness("harness_exception", …)`) **before** constructing a `DistinctnessGateRecord`. No PASS, no FAULT_FAILURE, no invented third outcome, and no gate record for that run.
- **Consequence:** the C4 family run has no stop record and isn't complete (C4 completion needs a passing gate), so `family_state` reports it **stopped at `family-run:<id>`**, which needs an owner review. The repair makes the command report this failure clearly, and never catches it into a gate record.
- The historical C4 gate and its `fault_failure` stay untouched.

### A11. Three stale timing docstrings

§19 item 7 named two. The repair updates all three statements that contradict 0041:
- `harness.evaluate_distinctness`: "Presence and absence of the predeclared evidence only: no timing threshold, no count threshold."
- `inspect.distinctness_evidence`: "the gate reads presence only, never a count or a time threshold".
- `state.DistinctnessGateRecord`: "Timing is descriptive only: no threshold is applied."

The new wording is scoped accurately: C4 network-latency uses `WorkloadDegradation.fired_at` as an event boundary; there is no numeric scientific grace duration; the collector has an operational drain bound whose only expiry outcome is an evidence stop; other qualification semantics are unchanged. This confirmation pass edits no code.

### A12. Clock checks detect gross contradictions only

§14 stands: host clock for `fired_at` and the harness times, kubelet and container-runtime clock for log timestamps, and the unsafe direction is a kubelet clock behind the host. Its guarantee is narrowed: **the ordering checks detect only gross contradictions visible in the captured evidence** (a qualifying failure before injection, a record after the host finalization or read time, other impossible lifecycle orderings). They do not establish or verify synchronization, and they don't prove that a record close to `fired_at` was partitioned correctly under smaller skew. The comparable-clock relationship stays an explicit assumption, kept reviewable by storing both clocks' timestamps. No learned or arbitrary numeric skew tolerance and no clock-synchronization subsystem.

### A13. Auditability for continuous acquisition

Extends §12. The bundle can reconstruct the acquisition and its audit, by repository-consistent fields and without duplicate fields where one proof serves:
- **Lifecycle:** `not_before`; collector started; workload start where already part of the lifecycle evidence; injection; `fired_at` where applicable; `decision_read_time`; collector finalized; interval duration; the operational drain bound; whether a drain ran and its result.
- **Per pod or container instance:** pod name and UID; container; instance identity (current or previous); follower start and end; the `--since-time` used; bytes captured; raw record count; byte-bound hit; follow or read error; restart and replacement transitions; recovery attempted; first follower timestamp; newest follower timestamp before and after the drain; whether the continuity read ran, its bytes and bound hit; oldest and newest retained retrospective timestamps; retention reaches the follower's first record (yes/no); full match after the drain (yes/no); gap found (yes/no).
- **Aggregate:** counts by `line_level()` category (error, warn, info, unleveled).
- **Failure evidence:** kind, timestamp and pod/instance; network pre-alert and post-alert counts; upstream whole-interval count; first and last timestamp per partition; bounded examples per 0039 §2.
- **Derived:** collector complete, network `delayed`, upstream `unavailable`, each validated against the stored evidence beside it.

### A14. Diagnostic archive provenance

Supersedes §3's "An off-laptop copy is still the owner's to make." Diagnostic archive `~/SafeOps-backups/m11c-c4-diagnostic-both-20261205.tgz`, SHA-256 `1defc09f4a4c6c032d7b76d1573d2dbd44b240bbf42631efb8a1d705c5644705`. The off-laptop copy was completed by the owner on 2026-12-05, and its SHA-256 was verified identical. The local copy was re-verified for this amendment. It remains diagnostic evidence only, never qualification evidence.

### A15. Acceptance tests added by the review

Added to §19's matrix, which is otherwise retained:
- **Startup:** followers start with `--since-time=<not_before>`; they're established before `start_workload()`; records emitted between `not_before` and attach are recovered; the collector finalizes exactly once; no alternate or replacement observation.
- **Busy stream:** records in flight at `decision_read_time` appear in the continuity read, arrive through the drain, are not reported as a gap, and classification may proceed once continuity is complete.
- **Stalled follower:** the process stays alive, the retrospective interval has records it never delivers, the drain doesn't progress, the bound expires → ENVIRONMENT_STOP.
- **Quiet stream:** both captures empty, no artificial post-read record required, complete if everything else holds.
- **Middle-chunk skip:** early records captured, a middle chunk skipped, recent records captured again (newest timestamp looks healthy); the whole-interval comparison finds the missing chunk → ENVIRONMENT_STOP.
- **Silent omission near the end:** the follower progresses but a retained record at or before `decision_read_time` is still missing after the drain → ENVIRONMENT_STOP; the record is never merged and classified.
- **Drain bound:** explicit and recorded; expiry only ever ENVIRONMENT_STOP; never changes presence, absence or classification.
- **Restart and replacement:** restart without a gap; restart recovered through `--previous`; restart with an unrecoverable gap; replacement with continuity shown; replacement with an unprovable gap.
- **Rotation:** records already consumed survive a later simulated rotation; retained history starting after the follower's first record → ENVIRONMENT_STOP; disconnect plus recovery where rotation lost required history → ENVIRONMENT_STOP; `startedAt` alone never proves retention.
- **Whole-interval comparison:** retention reaches the first record and every retained record matches → continuity holds; retention doesn't reach it → ENVIRONMENT_STOP; both empty → quiet and complete permitted.
- **Gate:** incomplete evidence reaching the gate raises before any gate record; no `DistinctnessGateRecord` is written; `family_state` reports the run stopped at `family-run:<id>`.
- **Clock:** gross impossible orderings are rejected; no test claims synchronization is proven.
- **Docs:** all three docstrings of A11 are updated.

### A16. Mutation coverage

In addition to §19's mutants, the repair's mutants include at least: removing the `--since-time` startup coverage; accepting `startedAt` as retention proof; skipping the whole-interval comparison; comparing only a suffix; ignoring a missing middle record; merging a retrospectively found record and continuing; removing the drain; treating drain expiry as complete; letting the drain bound affect classification; ignoring a continuity-read bound hit; letting incomplete evidence become FAULT_FAILURE; writing a gate record after the defense-in-depth failure. Each must be killed.

**Unchanged:** every §1–§20 provision this amendment doesn't name, decisions 0033–0040, the design, the catalog, the families, seeds, `k`, the §20.2 items, §20.3 invalidation (this docs change invalidates no family; the repair will invalidate C1–C4 under the frozen classifier), §21, the §13 db-pool gates, and the requalification order of §17.

## Amendment, 2026-12-06: clock observation clarification

An independent code review of the repair (`f8e6054`) found two points where the implementation needed to match this decision more exactly. It is a **post-review clarification, made before any live run under Decision 0041; no live observation informed this change.** It isn't a post-observation methodology amendment. §1–§20 and the 2026-12-05 amendment above are kept as written; this amendment is authoritative where it names a provision. The decision's accepted status is unchanged.

**1. Record after finalization is an observation, not a gating contradiction.** A12's example that a log record timestamped after the host finalization or read time is a gating gross contradiction is superseded. Log timestamps come from the kubelet and container runtime, and the harness finalization time from the host: two clock domains. Followers keep delivering until they're closed, so under busy traffic a positive record-minus-finalization delta can occur with no evidence loss and no invalid lifecycle. The repaired harness stores that delta (`record_finalization_delta_s`, the newest record's time minus the host finalization time; `None` when no record was seen) as audit evidence, re-derived on validation, and it never makes the collector incomplete. A qualifying database failure timestamped before the injection remains a gating gross contradiction. No numeric clock-skew tolerance is introduced, and host/kubelet synchronization is not claimed: the delta is an observed cross-clock difference, not a skew measurement.

**2. Every required container instance needs follower coverage.** A1's continuous acquisition and A4's quiet-stream rule are clarified: the quiet-stream allowance (both the capture and the retained interval empty) applies only to an instance that was followed. A required container instance with no follower attachment is incomplete, whatever its transition or instance label, even if its retrospective read is empty, because an empty retained log alone never proves an instance was continuously observed. This is checked in the pure completeness rules, so stored evidence re-validates it. Every legitimately covered instance already has an attachment: from collector start, from a re-attachment, or inherited from the follower that covered a previous, intermediate or gone instance.

**Also, auditability only:** `workload_started_at` is recorded once `start_workload()` has returned, not before the call. `run["loaded"]` is still set before the call, so a start whose response was lost is still cleaned up. Follower stderr is drained continuously with a bounded diagnostic tail, never counted against the stdout byte bound and never evidence.

**Unchanged:** the `fired_at` event boundary; the network `delayed` and upstream `unavailable` rules; the whole-interval continuity audit; the drain rules; the stop classification; every other provision.
