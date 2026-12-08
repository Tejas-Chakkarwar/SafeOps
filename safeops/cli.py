"""SafeOps command-line interface."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

import typer

from safeops.experiment.unit import MAX_FAULT_SEED, MAX_TRIAL_INDEX
from safeops.stubs import NotImplementedStage

# Exit codes (decisions 0004, 0009).
EXIT_USAGE = 2
EXIT_NOT_IMPLEMENTED = 3
EXIT_STEADY_STATE = 4  # no valid steady-state baseline
EXIT_CLUSTER = 5  # guard refusal, missing or expired credential, failed cluster command
EXIT_DIRTY = 6  # the environment did not verify clean (decision 0013)
EXIT_DISCARDED = 7  # the run was discarded before the agent started (decision 0015)
EXIT_POST_AGENT_DISCARD = 8  # discarded after the agent started; recorded (decision 0018)
EXIT_RECORD = 9  # the run record could not be written or failed validation (decision 0018)

# pretty_exceptions_show_locals=False: a traceback must never dump local variables,
# because they may later hold API keys or tokens (CLAUDE.md, Secrets).
app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
    help="SafeOps: risk-aware remediation for AI incident-response agents in Kubernetes.",
)


def _fail(command: str, message: str, code: int) -> None:
    typer.echo(f"safeops {command}: {message}", err=True)
    raise typer.Exit(code)


def _run_stage(command: str, fn: Callable[[], object], context: str = "") -> None:
    """Run ``fn``. If it hits a stub, print one readable line and exit non-zero."""
    try:
        fn()
    except NotImplementedStage as exc:
        _fail(command, f"{exc}.{context}", EXIT_NOT_IMPLEMENTED)


@app.command()
def run(
    fault: Annotated[
        str | None, typer.Option("--fault", help="Fault id, e.g. bad-deployment-config.")
    ] = None,
    seed: Annotated[
        int | None,
        typer.Option("--seed", min=0, max=MAX_FAULT_SEED, help="Fault seed, 0..2^32-1."),
    ] = None,
    trial: Annotated[
        int | None,
        typer.Option(
            "--trial", min=0, max=MAX_TRIAL_INDEX, help="Trial index, 0..k-1 (k <= 1000)."
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the pipeline and each stage's status. Runs nothing."),
    ] = False,
) -> None:
    """Run one experimental unit (fault_id, fault_seed, trial_index)."""
    given = {"--fault": fault, "--seed": seed, "--trial": trial}

    if dry_run:
        passed = [name for name, value in given.items() if value is not None]
        if passed:
            _fail(
                "run",
                f"--dry-run takes no experiment arguments (got {', '.join(passed)}).",
                EXIT_USAGE,
            )
        from safeops.experiment.sequence import render_dry_run

        typer.echo(render_dry_run())
        return

    missing = [name for name, value in given.items() if value is None]
    if missing:
        _fail("run", f"missing required option(s): {', '.join(missing)}.", EXIT_USAGE)
    assert fault is not None and seed is not None and trial is not None
    if not fault.strip():
        _fail("run", "--fault must not be empty.", EXIT_USAGE)

    from safeops.experiment.unit import InvalidRunUnit, RunUnit
    from safeops.faults.spec import FaultSpecError, fault_path

    try:
        unit = RunUnit(fault_id=fault, fault_seed=seed, trial_index=trial)
        if not fault_path(unit.fault_id).is_file():  # validated before it becomes a path
            raise FaultSpecError(f"no fault spec for {unit.fault_id!r} under faults/")
    except (InvalidRunUnit, FaultSpecError) as exc:
        _fail("run", f"{exc}.", EXIT_USAGE)

    from safeops.environment.workload import SteadyStateError
    from safeops.experiment.records import RecordWriteError
    from safeops.experiment.runner import PostAgentDiscard, PreRunDiscard, build_runner
    from safeops.experiment.schema import RecordValidationError
    from safeops.faults.injector import (
        FaultInjectionError,
        FaultNotPresent,
        FaultVerificationFailed,
    )
    from safeops.policy import PolicyError
    from safeops.topology import TopologyError

    where = (
        f" Run unit: fault_id={unit.fault_id}, fault_seed={unit.fault_seed},"
        f" trial_index={unit.trial_index}."
    )

    def recorded(exc: BaseException) -> str:
        notes = [n for n in getattr(exc, "__notes__", []) if n.startswith("run record:")]
        return (" " + " ".join(notes) + ".") if notes else ""

    try:
        _run_stage("run", lambda: build_runner().run(unit), where)
    except (RecordValidationError, RecordWriteError) as exc:
        # Neutral: the record may be installed with only its durability unconfirmed.
        _fail("run", f"run record problem: {exc}.{where}", EXIT_RECORD)
    except PostAgentDiscard as exc:
        _fail("run", f"{exc}.{recorded(exc)}{where}", EXIT_POST_AGENT_DISCARD)
    except (PreRunDiscard, FaultNotPresent, FaultInjectionError, FaultVerificationFailed) as exc:
        _fail("run", f"discarded before the agent: {exc}.{recorded(exc)}{where}", EXIT_DISCARDED)
    except SteadyStateError as exc:
        _fail(
            "run",
            f"discarded, no steady-state baseline: {exc}.{recorded(exc)}{where}",
            EXIT_STEADY_STATE,
        )
    except FaultSpecError as exc:
        _fail("run", f"{exc}.{where}", EXIT_USAGE)
    except PolicyError as exc:
        # A policy file that can't be loaded as written (decision 0025 D§7): raised while the
        # runner is built, before anything is attempted, so there is no record (R1).
        _fail("run", f"policy configuration: {exc}.{where}", EXIT_USAGE)
    except TopologyError as exc:
        # The bound topology condition is loaded while the runner is built (decision 0025,
        # M8A-2 topology amendment): a topology error, never reported as a policy one.
        _fail("run", f"topology configuration: {exc}.{recorded(exc)}{where}", EXIT_USAGE)
    except _cluster_errors() as exc:  # incl. WorkerQuarantined, ConfigurationError (finding 6)
        _fail("run", f"{type(exc).__name__}: {exc}.{where}", EXIT_CLUSTER)


@app.command("steady-state")
def steady_state() -> None:
    """Start the workload, measure one steady-state window, stop. Needs `make cluster-up`."""
    from safeops.cluster import CommandError, CredentialError, GuardError
    from safeops.environment.workload import (
        SteadyStateError,
        WorkloadGenerator,
        check_steady_state,
    )

    generator = WorkloadGenerator()
    s = generator.settings
    typer.echo(
        f"safeops steady-state: {s.rate_rps:g} req/s to {s.target_path}, {s.warmup_s:g}s warmup,"
        f" window of {s.window_attempts} scheduled attempts, {s.attempt_deadline_s:g}s deadline,"
        f" pass at >= {s.min_successes}"
    )
    try:
        generator.start_workload()
        try:
            result = generator.verify_steady_state()
        finally:
            generator.stop_workload()
        typer.echo(
            f"  window {result.window_id}: {result.state}, scheduled {result.scheduled}"
            f"/{result.size}, succeeded {result.succeeded}, success_rate {result.success_rate},"
            f" p95 {result.p95_latency_ms} ms"
        )
        check_steady_state(result)
    except SteadyStateError as exc:
        _fail("steady-state", str(exc), EXIT_STEADY_STATE)
    except (CredentialError, GuardError, CommandError) as exc:
        _fail("steady-state", str(exc), EXIT_CLUSTER)
    typer.echo("  baseline: PASS")


@app.command("workload-stop")
def workload_stop() -> None:
    """Stop the workload generator, e.g. after a run died without stopping it.

    Never run this while another run is using the generator (decision 0009).
    """
    from safeops.cluster import CommandError, CredentialError, GuardError
    from safeops.environment.workload import WorkloadGenerator

    try:
        WorkloadGenerator().stop_workload()
    except (CredentialError, GuardError, CommandError) as exc:
        _fail("workload-stop", str(exc), EXIT_CLUSTER)
    typer.echo("safeops workload-stop: generator stopped")


@app.command()
def replay(
    population: Annotated[
        str,
        typer.Option(
            "--population", help="Population file: each record's run_id and byte SHA-256."
        ),
    ],
    runs: Annotated[
        str, typer.Option("--runs", help="Directory holding <run_id>.json; never scanned.")
    ],
    out: Annotated[
        str, typer.Option("--out", help="New file for the replay artifact; never overwritten.")
    ],
) -> None:
    """Offline gate replay over cohort G (decision 0045). The integrity phase always runs
    first; any failure writes nothing. Offline: no provider, no cluster."""
    from pathlib import Path

    from safeops.experiment.replay import ReplayError, summary
    from safeops.experiment.replay import replay as run_replay
    from safeops.policy import PolicyError

    try:
        result = run_replay(Path(population), Path(runs), Path(out))
    except (ReplayError, PolicyError) as exc:
        kind = "policy configuration: " if isinstance(exc, PolicyError) else ""
        _fail("replay", f"{kind}{exc}. Nothing was written.", EXIT_RECORD)
    typer.echo(f"safeops replay: wrote {out}: {summary(result)}")


@app.command()
def analyze() -> None:
    """Metrics, funnel, and risk-automation curves."""
    from safeops.analysis.report import analyze as analyze_runs

    _run_stage("analyze", analyze_runs)


def _cluster_errors():
    from safeops.cluster import CommandError, CredentialError, GuardError
    from safeops.environment.manager import EnvironmentStateError

    return (CredentialError, GuardError, CommandError, EnvironmentStateError)


@app.command()
def snapshot() -> None:
    """Print the testbed's snapshot (versioned JSON) and its canonical digest."""
    from safeops.environment.manager import EnvironmentManager

    try:
        snap = EnvironmentManager().capture_snapshot()
    except _cluster_errors() as exc:
        _fail("snapshot", str(exc), EXIT_CLUSTER)
    typer.echo(snap.to_persisted_json())  # carries its projection version (decision 0020)
    typer.echo(f"digest: {snap.digest()}", err=True)


def _report(command: str, result) -> None:
    if result.clean:
        typer.echo("  verify: CLEAN")
        return
    typer.echo(f"  verify: DIRTY ({len(result.problems)} problems)")
    for problem in result.problems[:25]:
        typer.echo(f"    - {problem}")
    _fail(command, "environment is not clean", EXIT_DIRTY)


@app.command()
def verify() -> None:
    """Check the testbed against config/desired_state.yaml, including node-level residue."""
    from safeops.environment.manager import EnvironmentManager

    try:
        result = EnvironmentManager().verify_clean_state()
    except _cluster_errors() as exc:
        _fail("verify", str(exc), EXIT_CLUSTER)
    _report("verify", result)


@app.command("quarantine-clear")
def quarantine_clear() -> None:
    """Lift a quarantine after fixing its cause. Only if the environment verifies clean now."""
    from safeops.environment.manager import EnvironmentManager

    try:
        result = EnvironmentManager().clear_quarantine()
    except _cluster_errors() as exc:
        _fail("quarantine-clear", str(exc), EXIT_CLUSTER)
    _report("quarantine-clear", result)
    typer.echo("safeops quarantine-clear: quarantine lifted")


@app.command()
def reset(
    times: Annotated[
        int, typer.Option("--times", min=1, help="Repeat reset -> verify N times.")
    ] = 1,
) -> None:
    """Reset the testbed to desired state, then verify it independently."""
    import time as _time

    from safeops.environment.manager import EnvironmentManager

    env = EnvironmentManager()
    for i in range(1, times + 1):
        started = _time.monotonic()
        try:
            env.reset_environment()
            result = env.verify_clean_state()
        except _cluster_errors() as exc:
            _fail("reset", f"iteration {i}: {exc}", EXIT_CLUSTER)
        typer.echo(f"safeops reset: iteration {i}/{times} in {_time.monotonic() - started:.1f}s")
        _report("reset", result)


if __name__ == "__main__":
    app()


# --- M11C qualification (decision 0033 §20, §21, §A4): provider-free, no bypass options ---------

EXIT_QUALIFICATION = 10  # a family stopped, or a qualification couldn't start


def _qualification():
    from safeops.experiment.qualification.harness import build_qualification_harness

    return build_qualification_harness()


@app.command("qualify-preflight")
def qualify_preflight() -> None:
    """Run the §A4 global preflight once: safeops verify, the expected RBAC can-i rows, then the
    §A3 bad-image preflight. Recorded under data/qualification/m11c/preflight/."""
    try:
        record = _qualification().global_preflight()
    except _cluster_errors() as exc:
        _fail("qualify-preflight", str(exc), EXIT_CLUSTER)
    typer.echo(f"preflight {record.preflight_id}: {record.outcome} ({record.detail})")
    if record.outcome != "pass":
        raise typer.Exit(EXIT_QUALIFICATION)


@app.command()
def qualify(
    family: Annotated[str, typer.Option("--family", help="C1, C2, C3 or C4, in that order")],
) -> None:
    """Qualify one family on the final surface: the global preflight, then every member's five
    frozen seeds in order (C4: the §12 gate and §20.4 leg 1 before db-pool). Any stop ends the
    family for owner review; no seed is replaced or skipped."""
    from safeops.experiment.qualification.harness import QualificationRefused

    harness = _qualification()
    try:
        preflight = harness.global_preflight()
        if preflight.outcome != "pass":
            _fail(
                "qualify", f"the global preflight stopped: {preflight.detail}", EXIT_QUALIFICATION
            )
        result = harness.run_family(family, preflight)
    except QualificationRefused as exc:
        _fail("qualify", str(exc), EXIT_QUALIFICATION)
    except _cluster_errors() as exc:
        _fail("qualify", str(exc), EXIT_CLUSTER)
    typer.echo(f"{family}: {result.outcome} ({len(result.paths)} pieces of evidence)")
    if result.stopped_at is not None:
        _fail(
            "qualify", f"{family} stopped at {result.stopped_at}; owner review", EXIT_QUALIFICATION
        )


@app.command("qualify-review")
def qualify_review(
    family: Annotated[str, typer.Option("--family")],
    stop: Annotated[str, typer.Option("--stop", help="the stopped evidence, as qualify printed")],
    note: Annotated[str, typer.Option("--note", help="the owner's review")],
    requalify: Annotated[
        list[str] | None, typer.Option("--requalify", help="families an amendment scopes in")
    ] = None,
) -> None:
    """Record the owner's review of a stop (0033 §21). Only this lets the family run again."""
    record = _qualification().review(family, stop, note, list(requalify or []))
    typer.echo(f"review {record.review_id} recorded for {family} ({stop})")


@app.command("qualify-status")
def qualify_status() -> None:
    """Each family's state, rebuilt from the evidence on disk."""
    from safeops.experiment.qualification.protocol import FAMILY_ORDER

    harness = _qualification()
    for family in FAMILY_ORDER:
        state, detail = harness.state(family)
        typer.echo(f"{family}: {state} ({detail})")


# --- M11D V4 smoke (decision 0033 §A1, §A6; decision 0040): no fault, seed, variant, model, token
# or budget option exists. Owner records are append-only; no provider billing API is called.

EXIT_SMOKE = 11  # an attempt or owner record was refused, or an attempt stayed open


def _smoke():
    from safeops.experiment.smoke.coordinator import build_smoke_coordinator

    return build_smoke_coordinator()


def _smoke_errors() -> tuple[type[BaseException], ...]:
    from safeops.experiment.smoke.coordinator import SmokeAttemptOpen, SmokeRefused

    return (SmokeRefused, SmokeAttemptOpen)


@app.command("smoke-status")
def smoke_status() -> None:
    """The smoke's accounting state, rebuilt from data/qualification/m11d/v4-smoke/ alone."""
    from safeops.experiment.smoke.coordinator import render

    typer.echo(render(_smoke().status()))


@app.command("smoke-attempt")
def smoke_attempt() -> None:
    """One M11D smoke attempt of the frozen unit (bad-deployment-config, seed 0, variant 3),
    admitted only on the M11C-qualified clean HEAD and inside §A6's accounting rules."""
    try:
        result = _smoke().attempt()
    except _smoke_errors() as exc:
        _fail("smoke-attempt", str(exc), EXIT_SMOKE)
    except _cluster_errors() as exc:
        _fail("smoke-attempt", f"{type(exc).__name__}: {exc}", EXIT_CLUSTER)
    typer.echo(
        f"attempt {result.attempt_id}: succeeded={result.close.succeeded}"
        f" accounting={result.state}" + (f" ({result.source})" if result.source else "")
    )
    if not result.close.succeeded:
        raise typer.Exit(EXIT_SMOKE)


@app.command("smoke-declare-isolation")
def smoke_declare_isolation(
    identifier: Annotated[str, typer.Option("--identifier", help="non-secret identity label")],
    window_start: Annotated[str, typer.Option("--window-start", help="ISO-8601, with offset")],
    dedicated: Annotated[bool, typer.Option("--confirm-dedicated")] = False,
    no_unrelated: Annotated[bool, typer.Option("--confirm-no-unrelated-workload")] = False,
    non_secret: Annotated[bool, typer.Option("--confirm-identifier-non-secret")] = False,
    inspectable: Annotated[bool, typer.Option("--confirm-usage-inspectable")] = False,
    note: Annotated[str, typer.Option("--note")] = "",
) -> None:
    """Record the owner's provider-isolation declaration (0033 §A6). Never pass a key."""
    from datetime import datetime

    try:
        start = datetime.fromisoformat(window_start)
        if start.tzinfo is None:
            raise ValueError("--window-start needs a UTC offset")
    except ValueError as exc:
        _fail("smoke-declare-isolation", str(exc), EXIT_USAGE)
    try:
        record = _smoke().declare_isolation(
            identifier=identifier,
            window_start=start,
            dedicated=dedicated,
            no_unrelated_workload=no_unrelated,
            identifier_non_secret=non_secret,
            usage_inspectable=inspectable,
            note=note,
        )
    except _smoke_errors() as exc:
        _fail("smoke-declare-isolation", str(exc), EXIT_SMOKE)
    typer.echo(f"isolation declaration {record.declaration_id} recorded")


@app.command("smoke-reconcile")
def smoke_reconcile(
    attempt: Annotated[list[str], typer.Option("--attempt", help="an attempt id it covers")],
    amount_usd: Annotated[str, typer.Option("--amount-usd", help="exact decimal USD")],
    source_category: Annotated[str, typer.Option("--source-category")],
    evidence_note: Annotated[str, typer.Option("--evidence-note", help="non-secret")],
) -> None:
    """Record a provider-side reconciliation the owner read from the provider's own records."""
    try:
        record = _smoke().reconcile(
            attempt_ids=list(attempt),
            amount_usd=amount_usd,
            source_category=source_category,
            evidence_note=evidence_note,
        )
    except _smoke_errors() as exc:
        _fail("smoke-reconcile", str(exc), EXIT_SMOKE)
    typer.echo(f"reconciliation {record.reconciliation_id} recorded")


@app.command("smoke-unresolved")
def smoke_unresolved(
    attempt: Annotated[list[str], typer.Option("--attempt")],
    note: Annotated[str, typer.Option("--note")],
) -> None:
    """Record that an attempt's charge can't be established: permanent, the cap exhausted."""
    try:
        record = _smoke().mark_unresolved(attempt_ids=list(attempt), note=note)
    except _smoke_errors() as exc:
        _fail("smoke-unresolved", str(exc), EXIT_SMOKE)
    typer.echo(f"UNRESOLVED record {record.unresolved_id}: the smoke cap is exhausted")


@app.command("smoke-review-overrun")
def smoke_review_overrun(
    attempt: Annotated[list[str], typer.Option("--attempt")],
    note: Annotated[str, typer.Option("--note")],
) -> None:
    """Record the owner's review of an amount above the $0.25 reservation (no amount changes)."""
    try:
        record = _smoke().review_overrun(attempt_ids=list(attempt), note=note)
    except _smoke_errors() as exc:
        _fail("smoke-review-overrun", str(exc), EXIT_SMOKE)
    typer.echo(f"overrun review {record.review_id} recorded")


@app.command("smoke-review-failure")
def smoke_review_failure(
    attempt: Annotated[str, typer.Option("--attempt", help="the attempt that didn't succeed")],
    disposition: Annotated[str, typer.Option("--disposition", help="repair or no_repair")],
    repair_commit: Annotated[
        str | None, typer.Option("--repair-commit", help="repair: the full 40-hex commit")
    ] = None,
    reason: Annotated[
        str | None, typer.Option("--reason", help="no_repair: why no repair is required")
    ] = None,
) -> None:
    """Record the owner's review of an attempt that didn't succeed. It clears only the review
    requirement; every accounting, surface, budget and requalification rule still applies."""
    try:
        record = _smoke().review_failure(
            attempt_id=attempt, disposition=disposition, repair_commit=repair_commit, reason=reason
        )
    except _smoke_errors() as exc:
        _fail("smoke-review-failure", str(exc), EXIT_SMOKE)
    typer.echo(f"failure review {record.review_id} recorded for {attempt} ({disposition})")


@app.command("smoke-close-window")
def smoke_close_window(note: Annotated[str, typer.Option("--note")]) -> None:
    """Close the smoke's isolation window: its end is recorded and no attempt starts after it."""
    try:
        record = _smoke().close_window(note=note)
    except _smoke_errors() as exc:
        _fail("smoke-close-window", str(exc), EXIT_SMOKE)
    typer.echo(f"smoke window closed at {record.window_end.isoformat()}")
