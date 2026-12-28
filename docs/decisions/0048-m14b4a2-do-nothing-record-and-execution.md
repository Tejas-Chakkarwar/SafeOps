# 0048 — M14B-4a-2: the do-nothing record and do-nothing execution

**Status:** Recorded for M14B-4a-2 (2026-12-25) under the owner's rulings DN-OD-1, DN-OD-2, DN-OD-3 and OD-1-M, which are
quoted word for word below. DN-OD-2 directs that the do-nothing record schema be recorded here. This decision records the
schema and the implementation readings of those rulings; it adds no scientific rule of its own. Decision 0047 stays
authoritative for the campaign methodology, and the owner's rulings do not amend it. Before any do-nothing measurement
unit, any qualification, any live observation and any freeze: none has occurred.

## 1. The owner's rulings (word for word)

Mechanically copied from the M14B-4a-1 handover (`91a-b4a2-handover.md`); not paraphrased.

> Owner rulings for M14B-4a (do-nothing and OD-1):
>
> DN-OD-1: adopt the recommended taxonomy in `95-owner-decisions.md` using B1's committed rules, with no B1 change. Automatic retry only where retained structured evidence proves R1; otherwise an immediate unit-specific owner-review STOP. A fault that does not recover is a completed record, never a discard.
>
> DN-OD-2: approve the recommended record sketch, with two changes: the alert stage, including attribution verification, runs as in Phase A and its alert is recorded but never consumed; `effective` uses the same EffectivenessVerifier and recovery windows as Phase A. Record the schema as `docs/decisions/0048`.
>
> DN-OD-3: the next `safeops campaign run` after Phase-A completion executes the do-nothing block; no new subcommand; `phase_a.py` unchanged.
>
> OD-1-M: option (a), host-side NodeInspector observation of the running Chaos Mesh images, failing closed on any ambiguity; option (b) is left to B4b.
>
> Close QR-RV1 first as B4a-1; implement the above as B4a-2 in a fresh session.
>
> These owner rulings do not amend Decision 0047.
>
> Keep HIST-3's A8 credential bootstrap as the first live operation. This ruling authorizes selecting the OD-1 method; it does not authorize performing live observation now.

## 2. The recommendations DN-OD-1 and DN-OD-2 adopt (word for word)

DN-OD-1 adopts "the recommended taxonomy in `95-owner-decisions.md`" and DN-OD-2 approves "the recommended record
sketch". Both recommendations, mechanically copied from the M14B-4a evidence file `95-owner-decisions.md`:

> ## DN-OD-1 — the do-nothing failure taxonomy (no-record and discard)  [blocking]
> Question: which DN outcomes are discards (re-attemptable, R4) and which stop for owner review, and how are they recorded?
> Recommended resolution (needs NO B1 change; uses B1's committed fold exactly):
> (a) No-record (an admitted, started DN attempt with no record): agent_stage_entered is always false; reasons
>     provenance_capture_failure / preflight_failure (R1 class) are retryable discards; every other reason (incl. an
>     interrupted attempt recovered on restart as `unknown`, writer_failure, operator_abort, stub_abort) is a permanent
>     non-discard attempt with an immediate unit-specific owner-review STOP, resolved by A15.11 (leave_missing or
>     reattempt_same_unit). Automatic retry only where retained structured evidence proves R1 (mirrors the B3b-2a R1 ruling).
> (b) Discards: a DN record with discarded = true uses the record discard taxonomy's pairs that a no-agent run can reach:
>     phase "pre_agent" for failures before the point where Phase A would enter the agent stage (incl. ("pre_agent",
>     "pre_run_dirty"), which is the only pair B1 turns into the A16.2 rebuild obligation), and phase "post_agent" with cause
>     `infrastructure_failure` for an observation-stage infrastructure failure that prevents a valid observation or record
>     (A6). Agent-only causes (provider_failure, parse/agent/gate/execution causes) never occur. No self-healing / failure to
>     recover is a completed record, never a discard (A6).
> Alternatives that WOULD need a protected B1 change (state.py/manifest.py), each its own owner authorization: a retryable
> observation-stage no-record; DN-specific phase names (e.g. "pre_observation"/"observation"), which today would silently
> lose the A16.2 obligation for pre_run_dirty because REBUILD_DISCARD is ("pre_agent", "pre_run_dirty"); a stricter DN
> pair whitelist in B1.

> ## DN-OD-2 — the do-nothing record representation  [blocking]
> Question: approve the DN record schema (and whether B4a may record it as a new decision file, e.g. docs/decisions/0048,
> which this prompt does not authorize).
> Recommended sketch: format `safeops-m14-do-nothing-record`, version 1, a separate family outside SCHEMA_VERSIONS, written
> write-once to data/campaign/m14/do-nothing/<run_id>.json (never runs/); fields: run_id, role "do_nothing", unit
> (fault_id, fault_seed; no trial_index), started_at/finalized_at, provenance (as V4), is_pilot_run false, clock readings,
> steady_state, prefault/postfault/postaction snapshots, fault + fault_verification (as V4), alert-free (no alert or runtime
> context is built for an agent that does not exist — or, if the owner prefers parity, the alert is built and recorded but
> never consumed), stabilized, recovery_windows, effective (from the existing EffectivenessVerifier over the same windows,
> A6), no harm field, clean_state_verified, reset_verified, discarded / discard {stage, phase, cause, detail}; strict
> validator with the CLAUDE.md evidence-consistency invariants (effective vs recovery_windows; discard vs stage; reset vs
> clean-state) in the same change; Gate-v1 dependencies untouched (0047 §5). Classifier: a new writer is a shared surface
> (0047 §5) and invalidates every family (requalification is already in the sequence).

DN-OD-2's two changes to that sketch apply: the alert stage, attribution verification included, runs as in Phase A, and
its alert is recorded but never consumed; `effective` uses the same EffectivenessVerifier and recovery windows as Phase A.

## 3. The record family

- **Family and version.** `format: "safeops-m14-do-nothing-record"`, `format_version: 1`. A separate record family
  outside the Phase-A `SCHEMA_VERSIONS` family (0047 A6, §5; 0018 item 2): the V1–V4 run-record grammar never reads it
  (it has no `schema_version`), and its validator never reads a V1–V4 record. No Gate-v1 dependency changes; the V4
  component models (provenance, steady state, fault, fault verification, alert, windows, clock readings) are reused
  read-only for their own rules.
- **Location.** Written once to `<campaign_dir>/do-nothing/<run_id>.json`, that is
  `data/campaign/m14/do-nothing/<run_id>.json`. The manifest's `attempt_outcome.record_path` is
  `do-nothing/<run_id>.json` (never under `runs/`, which B1 refuses for do-nothing). The file is created exclusively
  (temporary file, fsync, hard link to the final name, directory fsync, mode 0444); an existing record is never
  overwritten or modified. A record that fails validation is never installed at the final name; it is kept for diagnosis
  under `do-nothing/rejected/` (never overwriting anything there), and the attempt then has no record (§5). After
  installation the stored bytes are reloaded and validated again.
- **Never in the population.** Membership of the replay population comes from B1's manifest alone and admits Phase-A
  canonical records only (population.py), read only from `runs/`; a do-nothing record is distinguishable by role, path,
  format and absent `schema_version`.

### 3.1 Fields (all required; `null` where the stage did not produce the value)

| field | type | meaning |
|---|---|---|
| `format`, `format_version` | constants | the family and version above |
| `run_id` | canonical lowercase UUID4 | the reserved run id; equals the file name's stem |
| `role` | `"do_nothing"` | the manifest role |
| `unit` | `{fault_id, fault_seed}` | the frozen pair; no `trial_index` (0047 §5) |
| `started_at`, `finalized_at` | UTC timestamps | run start; record finalization (no ordering rule: a wall-clock step is kept, never rejected, decision 0017 §6) |
| `provenance` | V4 provenance | as the V4 writer captures it; `is_pilot_run` must be `false` (0047 A6) |
| `clean_state_verified` | bool | the pre-run reset-and-verify result |
| `pre_run_clean_state` | `{clean, problem_count, problems}` | the pre-run clean-state evidence (problems bounded: at most 20 strings of at most 500 characters; `problem_count` is the full count) |
| `clock_before_load` | V2 clock reading or null | stage `clock_before_load` |
| `steady_state` | V4 steady state or null | stage `steady_state` |
| `prefault_snapshot_hash` | sha256 or null | stage `prefault_snapshot` |
| `fault` | V4 fault or null | stage `inject` (only after the 0034 §3.4 consistency check passed) |
| `fault_verified`, `fault_verification` | bool / V4 verification, or null | stage `verify_fault_present` |
| `fault_verification_window` | workload window or null | the held window, present exactly when the fault held |
| `postfault_snapshot_hash`, `postfault_settledness` | sha256 / settledness, or null | stage `postfault_snapshot` |
| `alert` | V4 alert or null | stage `alert`: built after the attribution check passed; recorded, never consumed |
| `stabilization_timed_out` | bool or null | stage `stabilization` |
| `post_observation_snapshot_hash` | sha256 or null | stage `postaction_snapshot` (no action was taken: the post-observation snapshot) |
| `recovery_windows` | list of recovery windows or null | stage `effectiveness`: the windows the EffectivenessVerifier measured |
| `effective`, `time_to_recovery_s` | bool / non-negative float, or null | stage `effectiveness`: the verifier's verdict and recovery time; set on a completed record only (a discarded record carries no verdict, as V4 keeps no outcome on a discard; its windows stay) |
| `clock_after_measurements`, `clock_change` | clock reading / change, or null | stage `clock_after_measurements` |
| `model_calls` | `[]` exactly | zero provider calls, structurally |
| `wall_seconds` | non-negative float | monotonic elapsed time |
| `post_run_clean_state` | `{clean, problem_count, problems}` or null | the post-run cleanup's evidence (stop load, reset, verify) |
| `reset_verified` | bool or null | the post-run reset result |
| `discarded` | bool | whether the attempt is a discard |
| `discard_reason` | `{stage, phase, cause, error}` or null | why (§4) |

There is no `harm`, `harmful`, trajectory, proposal, feature vector, gate, shadow gates, execution or `in_cohort_g`
field: no agent acts (0047 A6).

### 3.2 Evidence-consistency invariants (the strict validator; CLAUDE.md's invariant, in the same change)

1. **Shape.** Exactly the fields above, strict types, no extra keys, no NaN or infinity, `run_id` canonical.
2. **Effective vs recovery windows** (0024 §6, 0028 §3 §7, as V3/V4 state them): recovery windows exist only after a
   passed steady-state baseline and have its size; they close in order; every window but the last was measured complete
   and below `min_successes`; when `effective` is set the windows are non-empty, the last is complete, `effective` is true
   exactly when it reaches `min_successes`, `time_to_recovery_s` is set exactly when `effective` is true and equals the
   last window's `closed_at_s`. The last window closes no later than `wall_seconds` (verification is inside the run,
   V3). A completed record has its verdict and passed its steady-state baseline; a discarded record carries no
   verdict (V4: a discarded run has no outcome, so `effective` and `time_to_recovery_s` are null on every discard).
3. **Discard vs stage.** `discarded` is true exactly when `discard_reason` is set. The stage is one the do-nothing run
   traverses (pre_run_clean_state … alert, then stabilization, postaction_snapshot, effectiveness,
   clock_after_measurements; never runtime_context or an agent, parse, proposal, extract, gate, execute or harm stage);
   `phase` is the stage's phase (`stage_phase`); the cause is the stage's own specific cause (CAUSE_STAGE: pre_run_dirty,
   workload_generator_busy, no_steady_state, injection_failed, detection_unmeasurable, silent_non_injection,
   attribution_unverified) or `infrastructure_failure` at any stage after the pre-run check; `provider_failure`,
   `operator_abort` and `not_implemented` never occur. Every value a stage before the discard stage produces is present;
   nothing the discard stage or a later stage produces is present, except the recovery windows the verifier measured
   before failing at stage `effectiveness`. A completed record has every stage's value.
4. **Reset vs clean-state evidence.** `clean_state_verified == pre_run_clean_state.clean`, and `clean` is true exactly when
   `problem_count == 0`. A pre-agent discard runs no post-run cleanup: `reset_verified` and `post_run_clean_state` are
   null. A post-agent discard and a completed record ran it: `reset_verified == post_run_clean_state.clean`. A
   `pre_run_dirty` discard has `clean_state_verified` false and nothing measured; every other record has it true.
5. **Fault and verification.** The V4 component rules, and as V4 relates them: `provenance.fault_backends` equals
   `fault.backends` when a fault was injected; `fault_verified == fault_verification.present`; the held window is the
   last and only held observation's measurement; every observation's attempts equal the steady state's size; an alert
   exists only after a verification that held; an `attribution_unverified` discard follows a verification that held.
   As V4's `_evidence_problems` items 4 and 5 and its discard rules: the alert's name, target and symptom are the
   verified symptom's (`alert_name`, `target_service`, `expression`) and `alert.fired_at` is the first held
   observation's `observed_at`; a settled post-fault state reports no `last_changes`; a `silent_non_injection` discard
   follows a verification that did not hold; a completed record never follows a verification that did not hold.
   The field-by-field audit of every reused V4 rule (enforced, added, or not applicable because the field does not
   exist in this record) is kept with the B-1 repair evidence.
6. **Clock readings.** Each reading's offset and the change are exactly what the stored timestamps give (V2's rule); the
   change exists exactly when both readings do.
7. **No provider.** `model_calls == []`.

## 4. The discard taxonomy (DN-OD-1, adopting 95 (b))

The do-nothing runner uses the runner's own stages and the record discard causes: a failure before the point where Phase A
would enter the agent stage is phase `pre_agent` (incl. `("pre_agent", "pre_run_dirty")`, the only pair B1 turns into the
A16.2 rebuild obligation); an observation-stage infrastructure failure (stabilization, post-observation snapshot,
effectiveness measurement, the second clock reading) is `("post_agent", "infrastructure_failure")`. B1's committed fold
is unchanged: it counts each do-nothing discard separately and makes it re-attemptable (same pair, at most three
attempts); a pre-agent discard leaves the injected fault for the next run's pre-run reset (decision 0015), as Phase A
does; a post-agent discard is cleaned up first. **A fault that does not recover is a completed record with
`effective: false`, never a discard** (0047 A6; DN-OD-1).

## 5. No-record attempts (DN-OD-1, adopting 95 (a))

An admitted, started do-nothing attempt with no valid record at its path (a crash, an interrupt, a writer failure, an
interrupted process recovered on restart) is recorded from durable evidence only: status `no_record`, reason `unknown`,
`agent_stage_entered: false` (a do-nothing attempt has no agent stage; B1 refuses `true`). The orchestrator never infers an
R1 reason from a missing record, an exception or zero cost, exactly as Phase A (the B3b-2a R1 ruling); the do-nothing path
retains no structured R1 evidence, so automatic R1 retry does not arise, and B1 records a permanent non-discard attempt
with an immediate unit-specific owner-review STOP (resolved by A15.11 `leave_missing` or `reattempt_same_unit`).

## 6. Execution and entry point (DN-OD-3)

- `safeops campaign run` takes the exclusive campaign lock once and, under it, reconstructs B1's state: while Phase A is
  not complete it runs Phase A exactly as before (`PhaseACampaign`, unchanged, which still exits at Phase-A completion);
  once Phase A is complete, the run executes the do-nothing block in its frozen order
  (`safeops-m14-do-nothing-order-v1`, never regenerated). No subcommand or option is added.
- One do-nothing attempt: B1's next do-nothing position is reserved (no `trial_index`), admitted by B2 with the
  do-nothing role (every §9 check except the provider ones; no provider section, no capacity proof, no budget), started,
  run, and its outcome taken from the stored record. No provider accounting event exists for it (B1 refuses one).
- The run itself (§5, A6): pre-run reset and verify; the first clock reading; the load; the steady-state baseline; the
  pre-fault snapshot; the injection and its 0034 §3.4 check; fault verification; the settled post-fault snapshot; the
  alert stage exactly as Phase A (the attribution check, then the alert, recorded and never passed to anything); then,
  with no runtime context, agent, parser, extractor, gate or executor, the stabilization window, the post-observation
  snapshot, the EffectivenessVerifier over the same recovery windows and budget, the second clock reading; cleanup
  (stop, reset, verify); the record; then a dirty environment's quarantine rebuild through the attempt's campaign seam.
- The attempt's runner is a fresh final-path runner (`is_pilot_run = false`, A11) whose agent factory is a tripwire that
  refuses if called; its V4 writer is never used.

## 7. OD-1-M: the Chaos Mesh version observation

The admission platform section is `{kubernetes_version, kind_version, chaos_mesh_version}`. The Chaos Mesh version is
observed host-side through the established, identity-checked NodeInspector (no Kubernetes permission is widened): after
`verify_identity()`, two fixed read-only argvs on the kind node, `ctr --namespace k8s.io containers list` and
`ctr --namespace k8s.io tasks list`, give the running containers' image references. The Chaos Mesh images are the running
containers' references in the `ghcr.io/chaos-mesh/` namespace; the controller manager (`ghcr.io/chaos-mesh/chaos-mesh`) and
the daemon (`ghcr.io/chaos-mesh/chaos-daemon`) must both be running. Each reference must carry a tag and no digest; its
version is the tag without one leading `v`. Exactly one version across them is reported. Anything else fails closed: an
unreadable, unbounded or malformed listing, a running task with no listed container, a duplicate container, a missing
component, an untagged or digest reference, an unparsable version, or more than one version. The version is never taken
from `config/cluster.yaml` or any self-attested evidence. B2's admission compares the section with the freeze, unchanged.
Option (b), a bootstrap observation retained as campaign evidence, is B4b's. No live observation has been made; the
expected `ctr` output formats are confirmed only by that first live observation, which, before then, can only fail
closed.

## 8. Carried, not decided here

HIST-3 (the complete approved A8 bootstrap down/up is the first live operation), OD-1's live observation before live
admission, WQL-N1, A7/A7-N1, PERF-N1 (original ruling and the additive owner instruction), CR-N1, CF-DOC1, issue #11 (B4b),
the freeze, image-lock and capacity tooling (B4b), Revision 6. A new do-nothing writer is a shared surface (0047 §5): every
C1–C4 family must be requalified before the next qualification attempt.

## Amendment, 2026-12-28: owner ruling PLATFIX-1 (the Chaos Mesh version reader and the chart's DNS server)

**Status:** Recorded (2026-12-28) in the one follow-up commit after the LOCKFIX-1 commit
`2e82e2e414179ab3faf24a05859f0117ac347c0d`, before the image lock. **It does not amend Decision 0047.** The text above this
amendment is unchanged; where §7 states the Chaos Mesh rule, this amendment supersedes it. No Gate-v1 dependency,
configuration file, design text or `CLAUDE.md` changes: Gate v1 stays byte-identical to
`90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`, and every file outside the five paths of P.5 stays byte-identical to `2e82e2e`.

### P.1 The ruling, word for word

Source: `~/SafeOps-backups/m14-platfix-prompt/M14-PLATFIX-PROMPT.md`, SHA-256
`d92484b822501fb89f488ebc75620166dc1a3d481f45bc0d2773971a8ca61d90` (10549 bytes), §1. It is quoted from its recorded
file, `~/SafeOps-backups/m14-platfix/s00/owner-ruling-platfix-1.md` (2533 bytes, SHA-256
`9a81aa5349920659d8890ba440b86b476df6b3fcdbb47dc18fe9cafb960d04ad`), section "Ruling text (shown to the owner exactly as
below)". The owner approved it without change on 2026-12-28 ("approve", recorded in the same file).

> Owner ruling PLATFIX-1 (2026-12-28). This does not amend Decision 0047.
>
> 1. Live step 2 found that the pinned Chaos Mesh chart runs a third image under `ghcr.io/chaos-mesh/`, the DNS server `ghcr.io/chaos-mesh/chaos-coredns` (v0.2.8), whose tag is not the Chaos Mesh release version. Decision 0048 §7's rule "exactly one version across them" therefore refuses the real cluster. The rule is amended: the Chaos Mesh version is read only from the two required components, `ghcr.io/chaos-mesh/chaos-mesh` and `ghcr.io/chaos-mesh/chaos-daemon`. Both must be running, each with a tag and no digest, each tag a version `X.Y.Z` after removing one leading `v`, and the two versions must be equal. Any other running image under `ghcr.io/chaos-mesh/` must be `ghcr.io/chaos-mesh/chaos-coredns`, carrying a tag and no digest; it is not version-bearing and does not enter the version. Any other repository under that prefix, a digest reference, or anything else ambiguous fails closed as before. Every running image, `chaos-coredns` included, stays pinned by digest through the image lock and the admission image check.
> 2. I authorize one follow-up commit after `2e82e2e414179ab3faf24a05859f0117ac347c0d`, before the image lock, that may change only: `safeops/experiment/campaign/execution/production.py` (the reader and its docstring); the tests that cover this reader, and tests that must change because of it; `scripts/mutants.toml` where mutant line numbers or kill tests must follow the change, plus new mutants for the new rule; `tests/test_m14_repair_scope.py`, re-baselined so that the only commit allowed after this one is the image-lock template commit and every commit after the image-lock commit still fails; and one amendment appended to decision 0048 that records this ruling word for word. No Gate-v1 dependency, configuration file, design text or CLAUDE.md changes. The commit is reviewed independently before it is pushed, and needs green exact-SHA CI. After it, live step 2 is repeated from the start.

### P.2 The live evidence

Live step 2 (the first OD-1 platform reading, by hand; evidence `~/SafeOps-backups/m14-live/s02/`, whose `99-sha256.txt`
verifies 39/39) read the kind node's `ctr --namespace k8s.io containers list` and `tasks list`. Exactly three running
containers had an image under `ghcr.io/chaos-mesh/`:

- `ghcr.io/chaos-mesh/chaos-daemon:v2.8.8` (container `11456adad938…`, RUNNING);
- `ghcr.io/chaos-mesh/chaos-coredns:v0.2.8` (container `423ed5abc873…`, RUNNING);
- `ghcr.io/chaos-mesh/chaos-mesh:v2.8.8` (container `ce24f287b973…`, RUNNING).

`chaos-coredns` is the pinned chart's DNS server (its objects are in `config/bootstrap_scope.yaml`,
`chaos-mesh-chaos-dns-server-*`). By §7's rule the reader at `2e82e2e` collected the versions {2.8.8, 0.2.8} and raised
"the running Chaos Mesh images disagree on their version", so the production platform reader would refuse at the first
production reading and no freeze could be built with the right value. Step 2 stopped there; nothing was read or written
for the Chaos Mesh value. The design (Revision 6 §10.8: the running Chaos Mesh images, failing closed on any ambiguity)
needs no change.

### P.3 What changed

`safeops/experiment/campaign/execution/production.py`: one new constant, `CHAOS_MESH_UNVERSIONED =
("ghcr.io/chaos-mesh/chaos-coredns",)`, and `running_chaos_mesh_version` with its docstring. Every running
`ghcr.io/chaos-mesh/` image must still carry a tag and no digest (an empty tag now counts as no tag). A
`chaos-coredns` image that passes that check is skipped: it never enters the version or the set of components. Any
other repository under the prefix that is neither `chaos-coredns` nor one of the two required components fails closed
("a running Chaos Mesh image is not a known component"). The two components must both be running, each tag must be a
version `X.Y.Z` after removing one leading `v`, and their versions must be equal. Every earlier fail-closed case is
kept: an unreadable, unbounded or malformed listing, a running task with no listed container, a duplicate container or
task, a missing component, an untagged or digest reference, an unparsable version, and two versions. Before PLATFIX-1,
an additional `ghcr.io/chaos-mesh/` image of the same version (for example a dashboard) was accepted; it now fails
closed. The NodeInspector observation, the two fixed `ctr` argvs, the parsers and the admission comparison are
unchanged. The reader still sees references as `normalize_image_ref` gives them, so an untagged reference reaches it
as `:latest` (the form containerd stores). The image lock and the admission image check are unchanged and still pin
every running image, `chaos-coredns` included, by digest.

### P.4 Tests and mutants

`tests/test_m14b4a2_od1.py` gains: the live step-2 shape (the three rows above with their real container ids and pids,
plus a pause container) giving `2.8.8`; the components' version whatever the DNS server's tag; the version without the
DNS server, and with a stopped digest-named one; refusals for differing component versions beside the DNS server, the
DNS server by digest or by tag and digest, an unknown repository under the prefix (at another version and at the
components' version), a nested repository, a missing manager or daemon beside the DNS server, the DNS server alone and
a stopped daemon beside it, each with its reason; the DNS server untagged, with an empty tag, by digest or with a slash
in its tag, called directly; and the constants. One existing test changed because the old rule's expectation had to
follow the ruling: `test_an_extra_chaos_mesh_image_of_the_same_version_is_accepted` is now
`test_an_unknown_chaos_mesh_image_of_the_same_version_is_refused`. No other existing test changed.

`scripts/mutants.toml`: the mutants of this reader (`M14B4A2-41` to `-46`) are unchanged; their `old` text still occurs
exactly once and their kill nodes are unchanged. Seven mutants are added, `M14PFX-1` to `-7`: dropping the components'
equality check, accepting an unknown repository, accepting a digest-named `chaos-coredns`, reading the version from
`chaos-coredns`, refusing `chaos-coredns`, widening the unversioned set, and accepting an empty tag.

### P.5 The re-baseline of the rolling test, and the files

`tests/test_m14_repair_scope.py`, in LOCKFIX-1's form:
- `BASE` moves to `2e82e2e414179ab3faf24a05859f0117ac347c0d`. The first commit after it, and while it is uncommitted
  the working-tree change against it, must change exactly this follow-up's paths, each status M:
  `docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md`,
  `safeops/experiment/campaign/execution/production.py`, `scripts/mutants.toml`, `tests/test_m14_repair_scope.py` and
  `tests/test_m14b4a2_od1.py`. After it, the only commit allowed is the image-lock template commit (exactly
  `A config/campaign-images.json`, valid under the lock grammar), and every commit after the image-lock commit fails,
  whatever it contains (OQ-17 (e), unchanged).
- The commits already made stay accounted for: the closed chain `4d5a778..c2dcfae` (`2850aec`, `72f2605`, `c2dcfae`)
  under CI-FIX-1's rule, unchanged; and the LOCKFIX-1 commit `2e82e2e`, pinned to its parent `c2dcfae` and exactly
  LOCKFIX-1's five paths, with no merge, under LOCKFIX-1's rule. The closed pins of the repair commit and of Decision
  0050's commit, the component and class-member pins and the Gate-v1 blob pin are unchanged; the no-merge check now
  runs from `3a890ec` to `2e82e2e`.
- A new pin: against `2e82e2e`, `production.py` changes only in `running_chaos_mesh_version` and
  `CHAOS_MESH_UNVERSIONED`.

Exactly these five paths change. The frozen classifier treats the `production.py` change as a shared surface; every
C1–C4 family is requalified at step 8 (`safeops campaign qualify`) in any case.

### P.6 The sequence

The PLATFIX-1 commit comes after the LOCKFIX-1 commit and before the image-lock commit, which is still the last commit
the rolling test allows. `CLAUDE.md`'s "Next, in order" list does not show it; on that point it is superseded by this
amendment, and `CLAUDE.md` is not changed (ruling item 2). After this commit, live step 2 is repeated from the start.

### P.7 Conditions

Per the ruling, the commit is reviewed independently before it is pushed, and needs green exact-SHA CI.

### P.8 Clarification PLATFIX-1-C1, word for word

Source: `~/SafeOps-backups/m14-platfix-fixes-prompt/M14-PLATFIX-FIXES-PROMPT.md`, SHA-256
`dce3946b5d7879bbfd8daab79a02069e191d8e13bdb0dd5c2699e4a0fd8fef76` (8031 bytes), §1. It is quoted from its recorded
file, `~/SafeOps-backups/m14-platfix-fixes/s00/owner-clarification-platfix-1-c1.md` (1075 bytes, SHA-256
`28cf9eb71d9c2e9ad1091ed69ba87b6fd23e4973b902b38cbb8a1cb767929d5e`), section "Clarification text (shown to the owner
exactly as below)". The owner approved it without change on 2026-12-28 ("approve", recorded in the same file).

> Clarification PLATFIX-1-C1 (2026-12-28), to owner ruling PLATFIX-1. This does not amend Decision 0047. In ruling PLATFIX-1 item 1, "`ghcr.io/chaos-mesh/chaos-coredns`, carrying a tag and no digest" means an explicit version tag: after removing one leading `v`, the tag must be a version `X.Y.Z`. A reference that the production parser completes to `:latest`, or any other non-version tag, fails closed. The tag still does not enter the Chaos Mesh version. The candidate's paths and everything else in ruling PLATFIX-1 are unchanged.

Why: P.3's reader accepted any non-empty tag on `chaos-coredns`, and `normalize_image_ref` completes an untagged
reference to `:latest`, so an untagged `chaos-coredns` reaching the reader through the production parsers passed as
"carrying a tag". The live node's `chaos-coredns` is tagged `v0.2.8`.

What changed, within the five paths of P.5: in `running_chaos_mesh_version` a `chaos-coredns` reference is accepted
only if its tag, after removing one leading `v`, matches the reader's `X.Y.Z` pattern; otherwise it fails closed ("the
running Chaos Mesh DNS server's tag is not a version"). It still never enters the version. The docstring says so.
`normalize_image_ref` and the parsers are unchanged. Where P.3 says an untagged reference reaches the reader as
`:latest`, that reference now fails closed for `chaos-coredns`, as it already did for the two components.
`tests/test_m14b4a2_od1.py` gains tests through the production path (`ctr containers list` and `tasks list` text
through `parse_ctr_containers`, with `normalize_image_ref`, and `parse_ctr_tasks` into the reader, and through
`LiveReaders.platform`): an untagged `chaos-coredns`, completed to `:latest`, refuses; `chaos-coredns` with `latest` or
another non-version tag refuses; `chaos-coredns:v0.2.8` (the real shape) gives `2.8.8`; an untagged `chaos-mesh` or
`chaos-daemon` refuses; and an empty tag on any of the three, which the parser keeps as written, refuses as "carries no
version tag" (P.3). The existing direct-call tests are kept. One existing test followed the clarification:
`test_the_version_is_the_components_whatever_the_dns_servers_tag` no longer uses the DNS tag `latest` (now refused) and
uses `0.2.8` in its place. `scripts/mutants.toml` gains `M14PFX-8`, which drops the new check and is killed by a
production-path test. One existing entry's kill node followed the change: with the new check an empty `chaos-coredns`
tag also fails the version test, so `M14PFX-7` (dropping the empty-tag check) is no longer caught by the direct-call
empty-tag test, which asserts only a refusal; its kill node is now the production-path empty-tag test for
`chaos-coredns`, which asserts the reason. No other entry changed. `tests/test_m14_repair_scope.py` does not change: the
change stays inside `running_chaos_mesh_version`, which its pin already allows.
