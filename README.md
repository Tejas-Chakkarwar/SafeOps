# SafeOps

[![ci](https://github.com/Tejas-Chakkarwar/SafeOps/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tejas-Chakkarwar/SafeOps/actions/workflows/ci.yml)

**Risk-aware remediation for AI incident-response agents in Kubernetes.**

SafeOps is an incident-response system in which an AI agent investigates an alert with read-only tools, diagnoses the problem, and proposes a fix. Before that fix touches the cluster, a **safety gate** scores its operational risk and decides to execute it or escalate it to a human. Afterwards, two independent checks run: did the service recover (*effective*), and did the action cause new damage (*harmful*)?

The research question is how much autonomous remediation can be safely allowed at a given level of risk. The project answers it by comparing a risk-aware gate against simpler strategies (always act, always escalate, random, and a self-reported-confidence threshold) on resolution rate, harm, escalation rate, recovery time and cost, plotted as a risk-automation curve.

It's an MS Computer Science project at San José State University (CS297, Fall 2026 → CS298, Spring 2027), advised by Prof. Robert Chun.

> **Status:** under active development. Milestones 1–14 of 17 are complete. Milestone 14 froze the methodology (decision 0047) and ran the Phase-A campaign: 250 of 250 units completed with no discards, plus a separate 50-unit do-nothing block, on one model (decision 0052). Milestone 15 (analysis, the curve and the funnel) is next.
>
> The pipeline runs end to end against a live model: a reproducible testbed, a verified environment lifecycle, symptom-only alerts, an LLM agent with bounded read-only tools, the proposal parser, the Gate-v1 feature extractor and an always-act gate, the executor, the effectiveness and harm verifiers, and a validated, immutable run record.
>
> **Pilot results exist; final results do not.** Milestone 10's measurement pilot was one fault, one seed and five completed runs plus a qualification run. It chose the repeat count `k = 5` and measured cost, tokens and runtime. Those numbers exist to plan the campaign. They are not study conclusions.
>
> Gate v1 is frozen (decisions 0043 and 0044). Offline replay is implemented to decision 0045 and independently closed (decision 0046). Production replay is Gate-v1-only. It has run over the M14 campaign population, and its bit-for-bit integrity phase passed (decision 0052). The retained pilot and smoke records are Gate version 0, so production replay refuses them; a separate script checks them as historical compatibility evidence only. The final analysis and the risk-automation curve are still to come. A post-pilot audit (decision 0032) records the methodology corrections made before Milestone 11. See [Roadmap](#roadmap).

---

## How a run works

```
reset ─▶ verify clean ─▶ steady-state baseline ─▶ inject fault ─▶ verify symptom ─▶ settled baseline
                                                                                          │
   finalize record ◀── reset + verify ◀── effective? harmful? ◀── execute | escalate ◀── gate ◀── agent ◀── alert
```

Each run is one experimental unit, `(fault_id, fault_seed, trial_index)`, and writes exactly one immutable JSON record.

Design choices that keep the numbers honest:

- **An information wall.** The agent, feature extractor and gate never see the fault's identity, the seed or the remediation lists. The alert is built only from the fault's *observable symptom*, after the harness has measured it holding. An import test enforces the boundary.
- **Harm is measured against the post-fault snapshot,** not the pre-fault one, so the agent isn't blamed for the fault's own damage. Snapshots are canonical semantic projections, never raw object diffs.
- **Two safety layers.** A hard envelope (RBAC and an executor whitelist) makes some actions impossible. Within it, the gate judges what's *wise*, so harm stays measurable rather than hidden by the envelope.
- **Agent mistakes are results, not failures.** Only infrastructure and provider failures, failed resets, and silent non-injection are discarded, and even discards keep their record.
- **A fixed denominator.** Baselines and recovery are measured over fixed windows of scheduled requests on a load generator the system under test can't reach. Prometheus is never used for these measurements.

The full specification is [`docs/safeops-design.md`](docs/safeops-design.md) (Revision 5.1, frozen through the pilot). Every implementation decision since, with its reasoning, is in [`docs/decisions/`](docs/decisions/).

## Testbed

A local [kind](https://kind.sigs.k8s.io/) cluster with four services and a database:

```
load generator ─▶ gateway ─▶ orders ─┬─▶ inventory
                                     ├─▶ payment
                                     └─▶ postgres (StatefulSet)
```

The cluster also runs Prometheus, for the agent's telemetry, and [Chaos Mesh](https://chaos-mesh.org/), for network and resource faults. The service images are built reproducibly and verified by digest.

**Security model:** three identities.
- **`experiment-controller`** is the harness. It is namespace-scoped, uses a time-limited token, and never falls back to the admin credential.
- **`safeops-reader`** is read-only (Milestone 6).
- **`safeops-executor`** may patch only whitelisted resources, never StatefulSets (Milestone 8).

Every `kubectl` and `helm` call passes an explicit context, and a guard refuses anything outside the phase's scope.

## Quick start

**Prerequisites** (macOS, tested on Apple Silicon):
- Docker Desktop with about 8 GB of memory;
- `kind`, `kubectl`, `helm`;
- [`uv`](https://docs.astral.sh/uv/), which provides Python 3.12 from `.python-version`.

**Offline**, with no cluster needed:

```bash
make sync    # sync the local environment; dependency changes may refresh uv.lock
make test    # offline test suite
make lint    # ruff check + ruff format --check
```

**Live:**

```bash
make cluster-up      # create the kind cluster, build images, deploy the testbed
safeops steady-state # measure one 300-request baseline window
safeops verify       # check the testbed against config/desired_state.yaml
safeops reset        # reset to desired state, then verify
make cluster-test    # live RBAC, lifecycle, fault and run-record tests
make cluster-down
```

`safeops run --fault bad-deployment-config --seed 0 --trial 0` runs one complete experimental unit:
- reset, then steady state;
- fault injection and symptom verification;
- the agent's investigation;
- feature extraction, then the gate and the executor;
- effectiveness and harm verification;
- the post-run reset, then the immutable run record.

It needs a provider API key in the environment and makes real, billed model requests. Today the live gate is always-act (Phase A). `safeops run --dry-run` prints the stages and runs nothing.

`safeops replay --population <file> --runs <dir> --out <file>` is the offline gate replay (decision 0045):
- it is offline: no provider, no cluster;
- the population is explicit: a file listing each record's `run_id` and the SHA-256 of its bytes. Replay reads exactly those records and never scans the runs directory;
- a mandatory integrity phase runs before any scoring. It recomputes every stored shadow scalar and its 63 threshold decisions, which must match bit for bit;
- it then scores every strategy over one cohort G;
- it refuses to overwrite an existing output, and writes nothing if any check fails.

`safeops analyze` (Milestone 15) is still a loud stub.

## Repository layout

| Path | Contents |
|---|---|
| `safeops/` | The system: CLI, environment lifecycle, snapshots, faults, the model adapter and agent loop, the parser, feature extractor, gates and executor, the effectiveness and harm verifiers, run records, and pilot analysis |
| `testbed/` | The testbed services and load generator (Python), built into reproducible images |
| `manifests/`, `kind/` | Kubernetes manifests, Helm values, the kind cluster definition |
| `config/` | Topology, desired state, workload and cluster configuration; changing these changes the experimental condition |
| `faults/` | Fault specifications (YAML) |
| `docs/` | The design document and the decision log |
| `scripts/` | Repository-policy tooling, not part of the experiment |
| `tests/` | Offline tests; `tests/cluster/` holds the live-cluster tests |

## Quality bar

- **CI** ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) checks two things on every push.
  - It reproduces the offline checks from a clean checkout against the committed lockfile.
  - It enforces repository policy, all fail-closed:
    - the design document is frozen;
    - no generated data, local state or credentials are tracked;
    - the decision log is numbered without gaps.
- **Live tests run deliberately at milestone boundaries**, never in CI.
- **Hand-written, tested code** for the parts whose bugs produce wrong numbers without crashing: the canonicalizer, the run-record validator, the harm checker, the pilot analysis, and later the final metrics. Safety- and experiment-critical rules are covered by negative tests and mutation checks.

## Roadmap

| # | Milestone | Status |
|---|---|---|
| 1 | Scaffold, CLI, loud stubs | ✅ |
| 2 | Testbed, topology, workload generator | ✅ |
| 3 | Environment lifecycle and canonical snapshots | ✅ |
| 4 | First fault and symptom-only alert | ✅ |
| 5 | Run record schema and writer | ✅ |
| 6 | Read-only tools and `safeops-reader` RBAC | ✅ |
| 7 | Effectiveness verifier and harm checker | ✅ |
| 8 | Parser, feature extractor, gate, executor (with fabricated proposals) | ✅ |
| 9 | Model adapter and agent loop | ✅ |
| 10 | Measurement pilot: cost, tokens, runtime, variance; `k` chosen | ✅ |
| 11 | Fault catalog to 8–10 faults | ✅ |
| 12 | Gate v1: weights, conflict rules, evidence requirements | ✅ |
| 13 | Cohort builder and offline replay | ✅ |
| 14 | Freeze, then the Phase-A campaign and do-nothing runs | ✅ |
| 15–17 | Analysis, Helm packaging, demo | |

## License

Licensed under the [Apache License, Version 2.0](LICENSE). See [NOTICE](NOTICE).
